"""Tests for shared safe sizing and signature formatting in `python_repl_core.introspect`."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from python_repl_core.introspect import DISPLAY_BUDGET_CHARS, format_signature, measure_size
from python_repl_core.packages import InstallResult
from python_repl_core.preview import preview
from python_repl_core.recovery_copies import ReadCopyResult, SaveCopyResult


class IntrospectTests(unittest.TestCase):
    def test_install_receipt_uses_stored_fields_even_when_its_report_cannot_render(self) -> None:
        receipt = InstallResult(environment="workbench", changed=[{"name": "example"}])
        self.assertIn("example", preview({"receipt": receipt})["text"])
        detail = measure_size(receipt)
        self.assertEqual(detail["length"], 2)
        self.assertIsNone(detail["chars"])

        class Unregistered(InstallResult):
            def __len__(self):
                raise AssertionError("called a user hook")

        self.assertTrue(preview(Unregistered())["unsupported"])
        self.assertIsNone(measure_size(Unregistered())["length"])

    def test_only_observed_fields_of_registered_search_receipts_report_partial_data(self) -> None:
        class SearchReceipt(dict):
            pass

        receipt = SearchReceipt(matches=[], outputCapped=True)

        def coverage(value, **limits):
            return preview(value, _search_dict_types=(SearchReceipt,), **limits)["upstream_completeness"]

        self.assertEqual(coverage(receipt, items=1), "not_checked")
        self.assertEqual(coverage({"saved": receipt}), "incomplete")
        self.assertEqual(coverage(dict(receipt)), "not_checked")
        self.assertEqual(coverage(SearchReceipt(unreadable=[])), "not_checked")
        self.assertEqual(coverage(SearchReceipt(unreadable=[{"path": "missing"}])), "incomplete")
        self.assertEqual(coverage(SearchReceipt(truncated="yes")), "not_checked")

        class Collision:
            def __hash__(self):
                return hash("truncated")

            def __eq__(self, other):
                raise AssertionError("compared a stored user key")

        self.assertEqual(coverage(SearchReceipt({Collision(): True})), "not_checked")

    def test_copy_lengths_match_bounded_displays_without_calling_object_hooks(self) -> None:
        class Stored:
            def __repr__(self):
                raise AssertionError("rendered a copied value")

        names = [f"field {index} " + "字" * 200 for index in range(20)]
        issues = [{"name": name, "reason": "detail" * 200} for name in names]
        old = ReadCopyResult(values=dict.fromkeys(names, Stored()), failed=issues, skipped=[])
        current = ReadCopyResult(values={"kept": Stored()}, failed=[], skipped=issues)
        current._source_copy_id = "a" * 32
        saved = SaveCopyResult(copy_id="b" * 32, saved=names, skipped=issues)
        for receipt in (old, current, saved, SaveCopyResult(copy_id=None, saved=[], skipped=issues)):
            with self.subTest(kind=type(receipt).__name__):
                expected = len(repr(receipt))
                with (
                    patch.object(type(receipt), "__repr__", side_effect=AssertionError("rendered receipt")),
                    patch.object(ReadCopyResult, "source_copy_id", new_callable=PropertyMock,
                                 side_effect=AssertionError("read a property")),
                ):
                    detail = measure_size(receipt, expected)
                    self.assertEqual((detail["length"], detail["chars"], detail["status"]), (3, expected, "exact"))
                    self.assertEqual(measure_size([receipt], expected + 2)["chars"], expected + 2)
                    self.assertEqual(measure_size(receipt, expected - 1)["status"], "over_budget")

    def test_copy_metadata_keys_never_call_comparison_hooks(self) -> None:
        calls = []

        class Collision:
            def __init__(self, name):
                self.name = name

            def __hash__(self):
                return hash(self.name)

            def __eq__(self, other):
                calls.append("compared a stored key")
                return False

        issue = {Collision("reason"): "unverified", "name": "example"}
        receipts = [
            ReadCopyResult({Collision("values"): {}, "failed": [], "skipped": []}),
            SaveCopyResult({Collision("saved"): [], "skipped": [], "copy_id": None}),
            ReadCopyResult(values={}, failed=[issue], skipped=[]),
            ReadCopyResult(values={}, failed=[], skipped=[issue]),
            SaveCopyResult(copy_id=None, saved=[], skipped=[issue]),
        ]
        late = ReadCopyResult(values={}, failed=["retained"] * 100_000 + [issue], skipped=[])
        calls.clear()
        for receipt in receipts:
            sized = measure_size(receipt)
            self.assertEqual((sized["length"], sized["chars"], sized["over_budget"], sized["status"]),
                             (3, None, None, "unknown"))
            self.assertEqual(measure_size({"copy": receipt})["status"], "unknown")
            self.assertIn("unavailable view", repr(receipt))
        self.assertEqual(measure_size(late)["chars"], len(repr(late)))
        late["other"] = "outside the displayed metadata"
        self.assertEqual(measure_size(late)["chars"], len(repr(late)))
        self.assertEqual(calls, [])

    def test_format_signature_handles_type_checking_long_str_and_hostile_metaclass(self) -> None:
        calls: list[str] = []

        class HostileMeta(type):
            def __hash__(cls) -> int:
                calls.append("meta_hash")
                raise AssertionError("metaclass __hash__ invoked")

            def __eq__(cls, other: object) -> bool:
                calls.append("meta_eq")
                raise AssertionError("metaclass __eq__ invoked")

        class Arg(metaclass=HostileMeta):
            def __repr__(self) -> str:
                calls.append("repr")
                return "Arg()"

        ns: dict[str, object] = {"Arg": Arg}
        exec(
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from collections.abc import Sequence\n"
            "def f(xs: Sequence[str], /, a=2, b=Arg(), *, big=10**5000, txt='长' * 10000, flag: bool = False) -> int:\n"
            "    return len(xs)\n",
            ns,
        )
        fn = ns["f"]
        sig_e = format_signature("f", fn, default_mode="ellipsis")
        sig_t = format_signature("f", fn, default_mode="type")
        self.assertEqual(sig_e, "f(xs, /, a=2, b=..., *, big=..., txt=..., flag=False)")
        self.assertEqual(sig_t, "f(xs, /, a=2, b=<Arg>, *, big=<int>, txt=<str>, flag=False)")
        self.assertEqual(measure_size(Arg())["status"], "unknown")
        self.assertEqual(calls, [])

    def test_measure_size_distinguishes_length_chars_and_budget_safely(self) -> None:
        s_small = measure_size([1, 2, 3])
        self.assertEqual(s_small["type"], "list")
        self.assertEqual(s_small["length"], 3)
        self.assertEqual(s_small["chars"], 9)
        self.assertFalse(s_small["over_budget"])
        self.assertEqual(s_small["status"], "exact")

        s_over = measure_size([0] * 200_000)
        self.assertEqual(s_over["length"], 200_000)
        self.assertIsNone(s_over["chars"])
        self.assertTrue(s_over["over_budget"])
        self.assertEqual(s_over["status"], "over_budget")

        gen = (x for x in range(3))
        for unknown_val in (10**5000, gen):
            s_unk = measure_size(unknown_val)
            self.assertIsNone(s_unk["length"])
            self.assertIsNone(s_unk["chars"])
            self.assertIsNone(s_unk["over_budget"])
            self.assertEqual(s_unk["status"], "unknown")
        self.assertEqual(list(gen), [0, 1, 2])

        class CustomList(list):
            pass

        s_view = measure_size(CustomList([1, 2]), list_types=(CustomList,))
        self.assertEqual(s_view["type"], "CustomList")
        self.assertEqual(s_view["length"], 2)
        self.assertEqual(s_view["status"], "unknown")
        self.assertEqual(s_view["budget"], DISPLAY_BUDGET_CHARS)

    def test_stdlib_exact_types_preview_and_size_without_running_subclass_hooks(self) -> None:
        from collections import Counter, OrderedDict, defaultdict, deque
        from datetime import timedelta
        from decimal import Decimal
        import re
        from uuid import UUID

        samples = [
            Path("folder/file.py"),
            Counter({"a": 2}),
            defaultdict(int, {"x": 1}),
            OrderedDict([("k", "v")]),
            deque([1, 2, 3]),
            timedelta(seconds=9),
            Decimal("3.14"),
            UUID("12345678-1234-5678-1234-567812345678"),
            re.compile("pat.*"),
        ]
        for val in samples:
            pv = preview(val)
            sz = measure_size(val)
            self.assertFalse(pv["unsupported"], (val, pv))
            self.assertEqual(sz["status"], "exact", (val, sz))

        calls = []
        def trap(*args, **kwargs):
            calls.append("hook")
            raise AssertionError("subclass hook executed")

        for base in (Path, Counter, defaultdict, deque, timedelta, Decimal):
            sub = type(f"Bad{base.__name__}", (base,), {
                "__repr__": trap, "__str__": trap, "__len__": trap, "__iter__": trap, "items": trap,
            })
            inst = sub("x") if base is Path else sub()
            self.assertTrue(preview(inst)["unsupported"])
            self.assertEqual(measure_size(inst)["status"], "unknown")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
