"""Regression checks for published diagnoses and turns with no applicable review."""

import json
import tempfile
import unittest
from collections import Counter, defaultdict
from copy import deepcopy
from pathlib import Path
from zipfile import ZipFile

from bench_io import load_json
from dashboard_diagnosis import FORMAT_REVIEW, build_diagnosis


ROUND = Path(__file__).parent / "results" / "round-001"


class DashboardDiagnosisTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = load_json(ROUND / "records.json")
        cls.report = load_json(ROUND / FORMAT_REVIEW)

    def test_published_counts_preserve_official_grades_and_link_to_evidence(self):
        original = deepcopy(self.manifest)
        result = build_diagnosis(ROUND / "records.json", self.manifest)
        self.assertEqual(self.manifest, original)
        by_group = defaultdict(Counter)
        for run in self.manifest["runs"]:
            for turn in run["turns"]:
                row = result["runs"][run["id"]][str(turn["turn"])]
                category = row["category"]
                by_group[run["host"], run["mode"]][category] += 1
                self.assertEqual(category == "official_pass", turn["passed"])
                self.assertEqual(row["source"], "records.json" if turn["passed"] else FORMAT_REVIEW)
                self.assertTrue((ROUND / row["source"]).is_file())
        self.assertEqual(result["counts"], {
            "official_pass": 98, "content_pass": 80, "content_fail": 5,
            "missing_snapshot": 8, "invalid_object": 1,
        })
        self.assertEqual(by_group["dsh", "standard"], {
            "official_pass": 2, "content_pass": 39, "content_fail": 2,
            "missing_snapshot": 4, "invalid_object": 1,
        })
        self.assertEqual(by_group["dsh", "repl"], {
            "content_pass": 41, "content_fail": 3, "missing_snapshot": 4,
        })
        self.assertEqual(by_group["agy", "standard"], {"official_pass": 48})
        self.assertEqual(by_group["agy", "repl"], {"official_pass": 48})
        turns = result["runs"]
        self.assertEqual(turns["round-001-dsh-standard-A"]["1"]["category"], "content_pass")
        self.assertEqual(turns["round-001-dsh-repl-A"]["2"]["category"], "content_fail")
        self.assertEqual(turns["round-001-dsh-repl-A"]["16"]["category"], "missing_snapshot")
        self.assertEqual(turns["round-001-dsh-standard-B"]["1"]["category"], "invalid_object")

    def test_no_published_review_leaves_the_business_outcome_unknown(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "records.json"
            # Even identical old answers need evidence published for this batch.
            raw = dict(self.manifest, round="next")
            manifest.write_text(json.dumps(raw), encoding="utf-8")
            only_grades = build_diagnosis(manifest, raw)
            self.assertEqual(only_grades["counts"]["official_pass"], 98)
            self.assertEqual(sum(only_grades["counts"].values()), 98)
            manifest.with_name(FORMAT_REVIEW).write_text(json.dumps(self.report), encoding="utf-8")
            raw["independent_reviews"] = []
            self.assertEqual(build_diagnosis(manifest, raw), only_grades)
            raw["independent_reviews"] = None
            self.assertEqual(build_diagnosis(manifest, raw), only_grades)

        observed_path = ROUND / "observed-agy-repl.json"
        observation = build_diagnosis(observed_path, load_json(observed_path))
        self.assertEqual(observation["runs"], {})
        self.assertEqual(sum(observation["counts"].values()), 0)

    def test_numbered_examples_require_the_matching_packet_and_original_answer(self):
        runs = []
        for mode, number in (("standard", 1), ("repl", 2)):
            source = next(r for r in self.manifest["runs"] if r["id"] == f"round-001-dsh-{mode}-A")
            runs.append(dict(source, turns=[source["turns"][number - 1]]))
        raw = dict(self.manifest, runs=runs)
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "records.json"
            manifest.write_text(json.dumps(raw), encoding="utf-8")
            manifest.with_name(FORMAT_REVIEW).write_text(json.dumps(self.report), encoding="utf-8")
            packet = manifest.parent / raw["packs"]["A"]["path"]
            packet.parent.mkdir()
            missing_packet = build_diagnosis(manifest, raw)
            self.assertEqual(missing_packet["counts"]["content_pass"], 1)
            self.assertEqual(missing_packet["counts"]["content_fail"], 1)
            for row in missing_packet["runs"].values():
                self.assertNotIn("example", next(iter(row.values())))

            packet.write_bytes((ROUND / raw["packs"]["A"]["path"]).read_bytes())
            self.assertEqual(build_diagnosis(manifest, raw), missing_packet)
            for run in runs:
                archive_name = run["archive"]["path"]
                member = run["turns"][0]["reply_member"]
                with ZipFile(ROUND / archive_name) as original:
                    reply = original.read(member)
                with ZipFile(manifest.parent / archive_name, "w") as example_archive:
                    example_archive.writestr(member, reply)
            complete = build_diagnosis(manifest, raw)["runs"]
            format_only = complete[runs[0]["id"]]["1"]
            wrong_number = complete[runs[1]["id"]]["2"]
            self.assertTrue(format_only["example"] and wrong_number["example"])
            for value in ("120,991", "120,000", "4,880"):
                self.assertIn(value, format_only["detail"])
            for value in ("639", "4,266", "15,000"):
                self.assertIn(value, wrong_number["detail"])
            altered_turn = dict(runs[1]["turns"][0], final_sha256="0" * 64)
            changed = dict(raw, runs=[dict(runs[1], turns=[altered_turn])])
            self.assertEqual(build_diagnosis(manifest, changed)["runs"], {})

            bad_reply = runs[1]
            with ZipFile(manifest.parent / bad_reply["archive"]["path"], "w") as changed_archive:
                changed_archive.writestr(bad_reply["turns"][0]["reply_member"], b"changed answer")
            damaged = build_diagnosis(manifest, raw)["runs"][bad_reply["id"]]["2"]
            self.assertEqual(damaged, missing_packet["runs"][bad_reply["id"]]["2"])

            # The ZIP still opens after a byte is appended, but it is no longer the sealed packet.
            with packet.open("ab") as stream:
                stream.write(b"!")
            self.assertEqual(build_diagnosis(manifest, raw), missing_packet)

    def test_review_must_identify_the_same_turn_and_confirm_the_rerun(self):
        source = next(r for r in self.manifest["runs"] if r["id"] == "round-001-dsh-standard-A")
        run = dict(source, turns=source["turns"][:1])
        entry = next(r for r in self.report["turns"] if (r["mode"], r["campaign"], r["turn"]) == ("standard", "A", 1))
        report = dict(self.report, turns=[entry])
        raw = dict(self.manifest, runs=[run])
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "records.json"
            manifest.write_text(json.dumps(raw), encoding="utf-8")
            review_path = manifest.with_name(FORMAT_REVIEW)
            review_path.write_text(json.dumps(report), encoding="utf-8")
            self.assertEqual(build_diagnosis(manifest, raw)["counts"]["content_pass"], 1)
            for change in (
                {"host": "agy"}, {"mode": "repl"}, {"campaign": "B"}, {"pack_sha256": "0" * 64},
                {"turns": [dict(run["turns"][0], turn=2)]},
                {"turns": [dict(run["turns"][0], final_sha256="0" * 64)]},
                {"turns": [dict(run["turns"][0], grade_member="other.grade")]},
                {"turns": [dict(run["turns"][0], format_passed=True)]},
            ):
                with self.subTest(run_change=change):
                    altered = dict(raw, runs=[dict(run, **change)])
                    self.assertEqual(build_diagnosis(manifest, altered)["runs"], {})
            for rows in (
                [entry, entry],
                [dict(entry, judge={})],
                [dict(entry, grade_scope="workspace_required")],
                [dict(entry, diagnostic="not_graded_no_unique_object", extraction="multiple_json_fences")],
            ):
                with self.subTest(review_rows=rows):
                    review_path.write_text(json.dumps(dict(report, turns=rows)), encoding="utf-8")
                    self.assertEqual(build_diagnosis(manifest, raw)["runs"], {})


if __name__ == "__main__":
    unittest.main()
