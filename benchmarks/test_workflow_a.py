"""Recompute selected judge answers from the staged CSV records, outside SQLite."""

import csv
import io
import json
import math
import tempfile
import unittest
import zipfile
from collections import Counter
from pathlib import Path

import workflow_a
from bench_io import digest


class WorkflowATest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        pack = Path(folder.name) / "example.zip"
        with zipfile.ZipFile(pack, "w") as archive:
            workflow_a.build(archive, 20261129)
        cls.archive = zipfile.ZipFile(pack)
        cls.addClassCleanup(cls.archive.close)
        cls.key = json.loads(cls.archive.read("裁判/A/标准答案.json"))
        cls.files = json.loads(cls.archive.read("裁判/A/投放摘要.json"))

    def rows(self, path):
        with (
            self.archive.open(path) as raw,
            io.TextIOWrapper(raw, encoding="utf-8", newline="") as csv_file,
        ):
            yield from csv.DictReader(csv_file)

    def test_replay_revisions_window_tie_and_incomplete_upload(self):
        for path, record in self.files.items():
            body = self.archive.read(path)
            self.assertEqual(
                (len(body), digest(body)), (record["bytes"], record["sha256"])
            )
        clocks = {
            r["machine"]: int(r["offset_s"]) for r in self.rows("投放/A/01/clock.csv")
        }
        events = {}
        for turn in (1, 5, 7, 11, 13):
            for path in self.files:
                if (
                    not path.startswith(f"投放/A/{turn:02}/")
                    or not path.endswith(".csv")
                    or path.endswith("/clock.csv")
                ):
                    continue
                for row in self.rows(path):
                    event = int(row["event_id"])
                    old = events.get(event)
                    if old is None or int(row["rev"]) > int(old["rev"]):
                        events[event] = row
            active = [r for r in events.values() if r["op"] != "withdraw"]
            if turn != 5:
                expected = self.key["turns"][f"{turn:02}"]
                self.assertEqual(len(active), expected["events"])
                self.assertEqual(
                    sum(500 <= int(r["status"]) < 600 for r in active),
                    expected["errors"],
                )
            if turn == 1:
                window = [
                    r
                    for r in active
                    if 72000 <= int(r["local_s"]) - clocks[r["machine"]] < 90000
                ]
                errors = [r for r in window if 500 <= int(r["status"]) < 600]
                expected = self.key["turns"]["03"]
                self.assertEqual(len(errors), expected["errors"])
                self.assertEqual(
                    len({r["request_id"] for r in errors}), expected["failed_requests"]
                )
                p95 = sorted(int(r["latency_ms"]) for r in window)[
                    math.ceil(len(window) * 0.95) - 1
                ]
                self.assertEqual(p95, expected["p95_ms"])
            if turn == 7:
                ids = json.loads(self.archive.read("投放/A/08/ticket.json"))[
                    "event_ids"
                ]
                counts = Counter(
                    events[i]["service"]
                    for i in ids
                    if 500 <= int(events[i]["status"]) < 600
                )
                winners = sorted(
                    name for name, n in counts.items() if n == max(counts.values())
                )
                self.assertEqual(len(winners), 2)
                self.assertEqual(
                    self.key["turns"]["08"]["ranks"],
                    [{"count": max(counts.values()), "services": winners}],
                )
        receipt = json.loads(self.archive.read("投放/A/12/arrival/receipt.json"))
        for turn, complete in [(12, False), (13, True)]:
            submitted = self.archive.read(f"投放/A/{turn}/{receipt['file']}")
            self.assertEqual(
                (len(submitted), digest(submitted))
                == (receipt["bytes"], receipt["sha256"]),
                complete,
            )

    def test_grader_reads_answer_and_delivered_files(self):
        with tempfile.TemporaryDirectory() as workdir:
            desk = Path(workdir)
            files = self.key["files"]
            for name in ("decision.json", "handoff.json"):
                (desk / name).write_text(json.dumps(files[name]), encoding="utf-8")
            with (desk / "services.csv").open("w", newline="", encoding="utf-8") as out:
                csv_out = csv.DictWriter(
                    out, fieldnames=["service", "events", "errors", "p95_ms"]
                )
                csv_out.writeheader()
                csv_out.writerows(reversed(files["services.csv"]))
            for turn in range(1, 17):
                with self.subTest(turn=turn):
                    self.assertEqual(
                        workflow_a.grade(
                            self.key, turn, self.key["turns"][f"{turn:02}"], desk
                        ),
                        [],
                    )
            answers = self.key["turns"]
            for turn, wrong in [
                (3, {**answers["03"], "errors": 0}),
                (7, {**answers["07"], "new_this_delivery": 1200}),
                (8, {"ranks": []}),
                (12, {**answers["12"], "status": "complete"}),
            ]:
                self.assertTrue(workflow_a.grade(self.key, turn, wrong, desk))
            (desk / "decision.json").write_text("{}", encoding="utf-8")
            self.assertEqual(
                workflow_a.grade(self.key, 16, answers["16"], desk), ["decision.json"]
            )
