"""Offline evidence and replay tests using the first round's frozen synthetic packs."""

import argparse
import csv
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import grade_evidence
import records
import suite
from bench_io import digest, json_bytes

HERE = Path(__file__).resolve().parent
ROUND = HERE / "results" / "round-001"


class GradeEvidenceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "participant"
        self.workspace.mkdir()
        self.raw = self.root / "final.txt"
        self.evidence = self.root / "evidence.zip"

    def release(self, campaign, turn):
        pack = ROUND / "fixtures" / f"{campaign}.zip"
        with zipfile.ZipFile(pack) as archive, redirect_stdout(io.StringIO()):
            meta = json.loads(archive.read("suite.json"))
            for number in range(1, turn + 1):
                args = argparse.Namespace(workspace=self.workspace, turn=number)
                suite.release(args, archive, meta)
            key = json.loads(archive.read(f"裁判/{campaign}/标准答案.json"))
        return pack, key

    def grade(self, pack, turn, evidence=None, workspace=None, reply=None, host="dsh", cwd=None):
        command = [
            sys.executable, "-B", str(HERE / "records.py"), "grade-reply", "--host", host,
            "--pack", str(pack), "--turn", str(turn), "--workspace", str(workspace or self.workspace),
            "--reply", str(reply or self.raw),
        ]
        if evidence is not None:
            command.extend(["--evidence", str(evidence)])
        return subprocess.run(command, cwd=cwd, capture_output=True, timeout=30)

    def test_frozen_c10_rejected_reply_keeps_every_sealed_input_and_both_outputs(self):
        pack, key = self.release("C", 10)
        with zipfile.ZipFile(ROUND / "dsh-standard-C.zip") as historical:
            raw = historical.read("10.final.txt")
            official = historical.read("10.grade.stdout")
        self.raw.write_bytes(raw)
        for name in ("snapshot", "adjustments"):
            (self.workspace / (name + ".json")).write_bytes(json_bytes(key[name]))
        # Actual workspace bytes can differ from release bytes even when parsing short-circuits.
        (self.workspace / "input" / "contracts.json").write_bytes(b"changed before grade\r\n")
        (self.workspace / "ledger.csv").write_bytes(b"unrelated to turn 10")
        expected = {*key["snapshot"]["input_sha256"], "snapshot.json", "adjustments.json"}
        run = self.grade(pack, 10, self.evidence)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (1, official, b""))
        with zipfile.ZipFile(self.evidence) as archive:
            files = {n for n in archive.namelist() if not n.endswith("/")}
            expected_members = {"workspace/" + name for name in expected}
            self.assertEqual(files, {"manifest.json", "reply.txt", "grade.json"} | expected_members)
            self.assertEqual(archive.read("reply.txt"), raw)
            self.assertEqual(archive.read("grade.json"), official)
            for name in expected:
                self.assertEqual(archive.read("workspace/" + name), (self.workspace / name).read_bytes())
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(
                (manifest["host"], manifest["campaign"], manifest["turn"], manifest["exit_code"]),
                ("dsh", "C", 10, 1),
            )
            self.assertEqual(manifest["pack_sha256"], digest(pack.read_bytes()))
            self.assertEqual(manifest["missing_workspace_files"], [])
            self.assertNotIn(str(self.root), archive.read("manifest.json").decode())
            self.assertEqual(set(manifest["files"]), files - {"manifest.json"})
            for name, record in manifest["files"].items():
                data = archive.read(name)
                self.assertEqual(record, {"bytes": len(data), "sha256": digest(data)})
            replay = self.root / "replay"
            archive.extractall(replay)
        again = self.grade(pack, 10, workspace=replay / "workspace", reply=replay / "reply.txt")
        self.assertEqual((again.returncode, again.stdout, again.stderr), (1, official, b""))

    def test_a16_grades_archived_bytes_even_if_all_live_inputs_change(self):
        original, key = self.release("A", 16)
        pack = self.root / "judge.zip"
        shutil.copyfile(original, pack)
        raw = b"```JSON\r\n" + json_bytes(key["turns"]["16"]) + b"```\r\n"
        self.raw.write_bytes(raw)
        for name in ("handoff.json", "decision.json"):
            (self.workspace / name).write_bytes(json_bytes(key["files"][name]))
        with (self.workspace / "services.csv").open("w", newline="", encoding="utf-8-sig") as out:
            writer = csv.DictWriter(out, ["service", "events", "errors", "p95_ms"])
            writer.writeheader()
            writer.writerows(reversed(key["files"]["services.csv"]))
        sources = {name: (self.workspace / name).read_bytes() for name in key["files"]}
        real_grade = grade_evidence._grade

        def replace_live_inputs_then_grade(args, sealed_pack, payload):
            for name in sources:
                (self.workspace / name).write_bytes(b"arrived later")
            self.raw.write_bytes(b"later reply")
            pack.write_bytes(b"later pack")
            return real_grade(args, sealed_pack, payload)

        args = argparse.Namespace(
            host="agy", pack=pack, turn=16, workspace=self.workspace, reply=self.raw, evidence=self.evidence,
        )
        with (
            patch.object(grade_evidence, "_grade", replace_live_inputs_then_grade),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(records.grade_reply(args), 0)
        self.assertEqual(json.loads(out.getvalue()), {"passed": True, "failures": []})
        with zipfile.ZipFile(self.evidence) as archive:
            self.assertEqual(archive.read("reply.txt"), raw)
            self.assertEqual(archive.read("grade.json"), out.getvalue().encode())
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["pack_sha256"], digest(original.read_bytes()))
            for name, data in sources.items():
                self.assertEqual(archive.read("workspace/" + name), data)
            replay = self.root / "restore"
            archive.extractall(replay)
        again = self.grade(
            original, 16, workspace=replay / "workspace", reply=replay / "reply.txt", host="agy",
        )
        self.assertEqual((again.returncode, again.stdout, again.stderr), (0, out.getvalue().encode(), b""))

    def test_b8_wrong_reply_keeps_repos_inputs_checkpoint_and_only_original_job_files(self):
        pack, key = self.release("B", 8)
        job = key["answers"]["08"]["job"]
        job_dir = self.workspace / "evidence" / "jobs" / job
        job_dir.mkdir(parents=True)
        other_job = job_dir.with_name(job.removesuffix("-001") + "-002")
        other_job.mkdir()
        (other_job / "private.txt").write_bytes(b"other job content")
        for name in ("state.json", "final.json"):
            (job_dir / name).write_bytes(b"first instance, no rewrite")
        checkpoint = self.workspace / "evidence" / "06-state.json"
        checkpoint.write_bytes(b"actual checkpoint")
        (self.workspace / "work").mkdir()
        (self.workspace / "work" / "handoff.json").write_bytes(b"not requested until turn 9")
        with zipfile.ZipFile(pack) as archive:
            meta = json.loads(archive.read("suite.json"))
        expected = {n.split("/", 3)[3] for n in meta["inputs"] if int(n.split("/")[2]) <= 8}
        # The judge opens even extra repo files, while protected input trees are only listed for extras.
        (self.workspace / "repos" / "unexpected.txt").write_bytes(b"actual repo bytes")
        (self.workspace / "profiles" / "unexpected.txt").write_bytes(b"not opened by judge")
        expected.update(("repos/unexpected.txt", "evidence/06-state.json"))
        expected.update(f"evidence/jobs/{job}/{name}.json" for name in ("state", "final"))
        self.raw.write_bytes(b"preface\n{}\n")
        run = self.grade(pack, 8, self.evidence)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["failures"], ["缺少可解析的 JSON 答卷"])
        with zipfile.ZipFile(self.evidence) as archive:
            files = {
                n.removeprefix("workspace/") for n in archive.namelist()
                if n.startswith("workspace/") and not n.endswith("/")
            }
            self.assertEqual(files, expected | {"profiles/unexpected.txt"})
            for name in expected:
                self.assertEqual(archive.read("workspace/" + name), (self.workspace / name).read_bytes())
            self.assertIn(f"workspace/evidence/jobs/{other_job.name}/", archive.namelist())
            self.assertEqual(archive.read("workspace/profiles/unexpected.txt"), b"")
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["name_only_workspace_files"], ["profiles/unexpected.txt"])
            self.assertEqual(manifest["missing_workspace_files"], [])

    def test_b1_extra_protected_filename_replays_the_same_rejection(self):
        pack, key = self.release("B", 1)
        self.raw.write_bytes(json_bytes(key["answers"]["01"]))
        (self.workspace / "history" / "extra.txt").write_bytes(b"filename only")
        legacy = self.grade(pack, 1)
        self.assertEqual(json.loads(legacy.stdout)["failures"], ["主持投放目录有额外写入"])
        run = self.grade(pack, 1, self.evidence)
        self.assertEqual((run.returncode, run.stdout), (1, legacy.stdout))
        with zipfile.ZipFile(self.evidence) as archive:
            replay = self.root / "restore"
            archive.extractall(replay)
        again = self.grade(pack, 1, workspace=replay / "workspace", reply=replay / "reply.txt")
        self.assertEqual((again.returncode, again.stdout), (1, legacy.stdout))

    def test_missing_files_existing_destinations_and_workspace_output(self):
        pack, key = self.release("A", 9)
        self.raw.write_bytes(json_bytes(key["turns"]["09"]))
        run = self.grade(pack, 9, self.evidence)
        self.assertEqual((run.returncode, json.loads(run.stdout)["failures"]), (1, ["handoff.json"]))
        with zipfile.ZipFile(self.evidence) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["missing_workspace_files"], ["handoff.json"])
            self.assertIn("workspace/", archive.namelist())
            self.assertNotIn("workspace/handoff.json", archive.namelist())
        saved = self.evidence.read_bytes()
        dangling = self.root / "existing-link.zip"
        dangling.symlink_to(self.root / "absent")
        for target in (self.evidence, dangling, self.workspace / "nested.zip"):
            with self.subTest(target=target.name):
                run = self.grade(pack, 9, target)
                self.assertNotEqual(run.returncode, 0)
                self.assertEqual(run.stdout, b"")
        self.assertTrue(dangling.is_symlink())
        self.assertFalse((self.root / "absent").exists())
        self.assertFalse((self.workspace / "nested.zip").exists())
        self.assertEqual(self.evidence.read_bytes(), saved)

    def test_relative_host_inputs_and_an_aliased_workspace(self):
        frozen, key = self.release("A", 1)
        shutil.copyfile(frozen, self.root / "pack.zip")
        self.raw.write_bytes(json_bytes(key["turns"]["01"]))
        run = self.grade(
            Path("../pack.zip"), 1, Path("../evidence.zip"), workspace=Path("."),
            reply=Path("../final.txt"), cwd=self.workspace,
        )
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        alias = self.root / "participant-alias"
        alias.symlink_to(self.workspace, target_is_directory=True)
        (self.workspace / "outside").symlink_to(self.root, target_is_directory=True)
        evidence = self.root / "crossed.zip"
        linked = self.grade(frozen, 1, evidence, reply=alias / "outside" / self.raw.name)
        self.assertNotEqual(linked.returncode, 0)
        self.assertEqual(linked.stdout, b"")
        self.assertFalse(evidence.exists())

    def test_symlinked_file_directory_and_escaping_key_never_publish(self):
        pack, key = self.release("C", 9)
        self.raw.write_bytes(b"invalid answer")
        unrelated = self.root / "outside.txt"
        unrelated.write_bytes(b"outside this synthetic participant")
        snap = self.workspace / "snapshot.json"
        snap.symlink_to(unrelated)
        linked = self.grade(pack, 9, self.evidence)
        self.assertIn("符号链接", linked.stderr.decode())
        self.assertFalse(self.evidence.exists())
        snap.unlink()
        inputs = self.workspace / "input"
        outside_inputs = self.root / "outside-inputs"
        inputs.rename(outside_inputs)
        inputs.symlink_to(outside_inputs, target_is_directory=True)
        linked = self.grade(pack, 9, self.evidence)
        self.assertIn("符号链接", linked.stderr.decode())
        self.assertFalse(self.evidence.exists())
        inputs.unlink()
        for name in ("../outside.txt", str(unrelated), r"input\..\outside.txt", "private.txt"):
            with self.subTest(name=name):
                forged = self.root / "forged.zip"
                key["snapshot"]["input_sha256"] = {name: digest(unrelated.read_bytes())}
                with zipfile.ZipFile(pack) as original, zipfile.ZipFile(forged, "w") as out:
                    out.writestr("suite.json", original.read("suite.json"))
                    out.writestr("裁判/C/标准答案.json", json_bytes(key))
                result = self.grade(forged, 9, self.evidence)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
                self.assertFalse(self.evidence.exists())


if __name__ == "__main__":
    unittest.main()
