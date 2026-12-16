"""Synthetic positive, missing-argument, turn-boundary and evidence-origin checks."""

import hashlib
import io
import json
import tempfile
import unittest
import zipfile

from collections import Counter
from pathlib import Path

from actions import analyze_archive, native_action_equivalence
from bench_io import put_bytes
from records import INVENTORY, hash_stream


def packed(files):
    data = io.BytesIO()
    inventory = {}
    with zipfile.ZipFile(data, "w") as archive:
        for name, value in files.items():
            raw = value if isinstance(value, bytes) else json.dumps(value).encode()
            put_bytes(archive, name, raw)
            inventory[name] = hash_stream(io.BytesIO(raw))
        put_bytes(archive, INVENTORY, json.dumps(inventory).encode())
    data.seek(0)
    return data


def lines(rows):
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


class ActionCounts(unittest.TestCase):
    def test_dsh_model_blocks_only_and_fragmented_wire_arguments(self):
        def event(kind, **data):
            return {
                "params": {
                    "event": {
                        "type": kind,
                        "surfaceOp": "append",
                        "data": dict(turn=8, **data),
                    }
                }
            }

        args = [
            {"a": 1, "b": [1, 2]},
            {"b": [1, 2], "a": 1},
            {"a": 1, "b": [2, 1]},
            {"a": True, "b": [2, 1]},
        ]
        message = {
            "role": "assistant",
            "source": {"kind": "model"},
            "content": [
                {"type": "tool-call", "id": str(i), "name": "sample", "arguments": "{}"}
                for i in range(len(args))
            ],
        }
        log = [
            event("turn/start"),
            event("assistant/message", message=message),
            event("tool/call", callId="0", name="sample", arguments="{}"),
            event("tool/ptc-dispatch", name="nested"),
            event(
                "tool/result",
                message={"toolCallId": "0", "isError": True, "history": message},
            ),
            event("turn/end"),
        ]
        wire = []
        for i, v in enumerate(args):
            text = json.dumps(v)
            for part in [
                {
                    "index": i,
                    "id": str(i),
                    "function": {"name": "sample", "arguments": text[:4]},
                },
                {"index": i, "function": {"arguments": text[4:]}},
            ]:
                wire.append(
                    {"choices": [{"index": 0, "delta": {"tool_calls": [part]}}]}
                )
        wire.append(
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}
        )
        body = (
            b"".join(b"data: " + json.dumps(x).encode() + b"\n" for x in wire)
            + b"data: [DONE]\n"
        )
        member = "model/turn-01/01/response.body"
        changes = {
            "public": member,
            "replacements": {"private_gateway_account_field": 1},
        }
        files = {
            "run.json": {
                "host": "dsh",
                "turns": [{"turn": 1, "host_turn": 8, "tool_calls": {"sample": 4}}],
            },
            "archive-manifest.json": {
                "files": [
                    {
                        "public": "01.events.jsonl",
                        "replacements": {"runtime_workspace": 1},
                    },
                    changes,
                ]
            },
            "01.events.jsonl": lines(log),
            member: body,
        }
        turn = analyze_archive("dsh", packed(files))["turns"][0]
        self.assertEqual(
            (
                turn["tool_actions"],
                turn["exact_repeat_tool_calls"],
                turn["observed_error_results"],
            ),
            (4, 1, 1),
        )
        self.assertTrue(turn["native_count_matches"])
        changes["replacements"]["runtime_workspace"] = 1
        turn = analyze_archive("dsh", packed(files))["turns"][0]
        self.assertIsNone(turn["exact_repeat_tool_calls"])
        self.assertEqual(turn["complete_argument_calls"], 0)

    def test_original_equivalence_restarts_and_discloses_only_ordinals(self):
        stable = "round-001-agy-repl-B"
        private = "dedicated-fixture-value"
        same = {"name": "read", "args": {"path": private}}
        other = {"name": "edit", "args": {"path": private}}
        missing = {"name": "read"}
        groups = [[same, other, same, same], [other, missing, other]] + [
            [] for _ in range(14)
        ]
        files = {
            "scope.json": json.dumps(
                {"host": "agy", "mode": "repl", "campaign": "B"}
            ).encode(),
            "transcript_full.jsonl": lines(
                [
                    {
                        "step_index": i,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": calls,
                    }
                    for i, calls in enumerate(groups)
                ]
            ),
        }
        for idx, calls in enumerate(groups):
            files[f"turn-{idx + 1:02}/result.json"] = json.dumps(
                {
                    "turn": idx + 1,
                    "receipt_step": idx,
                    "reply_step": idx,
                    "tool_names": dict(Counter(call["name"] for call in calls)),
                }
            ).encode()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def seal():
                manifest = []
                for name, raw in files.items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_bytes(raw)
                    manifest.append(
                        {
                            "file": name,
                            "bytes": len(raw),
                            "sha256": hashlib.sha256(raw).hexdigest(),
                        }
                    )
                (root / "archive-checksums.json").write_text(
                    json.dumps(manifest), encoding="utf-8"
                )

            seal()
            derived = native_action_equivalence({stable: root})
            first, second, empty = derived["runs"][0]["turns"][:3]
            self.assertEqual(
                (first["ordinals"], first["exact_repeat_tool_calls"]), ([1, 2, 1, 1], 2)
            )
            self.assertEqual(
                (
                    second["ordinals"],
                    second["complete_argument_calls"],
                    second["exact_repeat_tool_calls"],
                ),
                ([1, None, 1], 2, None),
            )
            self.assertEqual(
                (empty["ordinals"], empty["exact_repeat_tool_calls"]), ([], 0)
            )
            encoded = json.dumps(derived, ensure_ascii=False)
            self.assertNotIn(private, encoded)
            self.assertNotIn(temp, encoded)
            self.assertNotRegex(encoded, r"[0-9a-f]{64}")
            (root / "transcript_full.jsonl").write_bytes(b"{}\n")
            with self.assertRaisesRegex(ValueError, "原本封存指纹"):
                native_action_equivalence({stable: root})
            receipt = json.loads(files["turn-01/result.json"])
            receipt["tool_names"] = {"read": 4}
            files["turn-01/result.json"] = json.dumps(receipt).encode()
            seal()
            with self.assertRaisesRegex(ValueError, "宿主收件"):
                native_action_equivalence({stable: root})

    def test_agy_redaction_absence_empty_args_and_turn_boundaries(self):
        def row(i, calls, source="MODEL", kind="PLANNER_RESPONSE"):
            return {
                "step_index": i,
                "source": source,
                "type": kind,
                "tool_calls": calls,
            }

        empty = {"name": "x", "args": {}}
        precise = [
            {"name": "x", "args": '{"v":1.000000000000000001}'},
            {"name": "x", "args": '{"v":1.000000000000000002}'},
        ]
        records = [
            row(0, [empty, empty, empty, {"name": "y", "args": {}}, *precise]),
            row(1, [empty], kind="GENERIC"),
            row(2, [empty], source="SYSTEM"),
            row(3, [empty]),
            row(4, [{"name": "x", "args": {"path": "masked"}}, empty]),
            row(5, [{"name": "x"}]),
            row(6, []),
        ]
        files = {
            "transcript_full.jsonl": lines(records),
            "redactions.json": [
                {
                    "location": "transcript_full.jsonl:4.tool_calls[0].args.path",
                    "replacements": 1,
                },
                {"location": "transcript_full.jsonl:0.content", "replacements": 1},
            ],
        }
        for i, (lo, hi, counts) in enumerate(
            [
                (0, 2, {"x": 5, "y": 1}),
                (3, 3, {"x": 1}),
                (4, 4, {"x": 2}),
                (5, 5, {"x": 1}),
                (6, 6, {}),
            ],
            1,
        ):
            files[f"turn-{i:02}/result.json"] = {
                "turn": i,
                "receipt_step": lo,
                "reply_step": hi,
                "tool_names": counts,
            }
        result = analyze_archive("agy", packed(files))
        self.assertEqual(len(result["turns"]), 16)
        self.assertEqual(
            [
                (t["tool_actions"], t["exact_repeat_tool_calls"])
                for t in result["turns"][:6]
            ],
            [(6, 2), (1, 0), (2, None), (1, None), (0, 0), (None, None)],
        )
        self.assertEqual(result["turns"][2]["argument_coverage"], 0.5)
        self.assertEqual(result["coverage"]["native_count_turns_matched"], 5)


if __name__ == "__main__":
    unittest.main()
