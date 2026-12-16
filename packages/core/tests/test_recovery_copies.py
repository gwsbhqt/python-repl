"""Keep original session copy manifests readable while isolating each session's list."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from python_repl_core import recovery_copies

try:
    import dill
except ImportError:
    dill = None


class RecoveryCopyViews(unittest.TestCase):
    def test_display_never_calls_hooks_on_values_or_mutated_metadata(self):
        calls = []

        class Trap:
            def __repr__(self):
                calls.append("repr")
                raise AssertionError("rendered a stored object")
            __str__ = __repr__

        value = Trap()
        names = ["x" * 1000 + str(i) for i in range(25)]
        saved = recovery_copies.SaveCopyResult(copy_id="1" * 32, saved=names, skipped=[])
        read = recovery_copies.ReadCopyResult(values={k: value for k in names}, failed=[], skipped=[])
        for receipt in (saved, read):
            self.assertLess(len(str(receipt).encode()), 1024)
            self.assertIn("more", repr(receipt))
            self.assertTrue(callable(receipt.values))
        self.assertIs(read["values"][names[0]], value)
        read.failed.append({"name": value, "reason": value})
        self.assertIn("<invalid text>", str(read))
        read["values"] = value
        self.assertIn("unavailable view", repr(read))
        self.assertEqual(calls, [])

    def test_value_method_metadata_collision_keyerror_and_missing_name_hint(self):
        calls = []

        class Trap:
            def __repr__(self):
                calls.append("repr")
                raise AssertionError("rendered a stored object")
            __str__ = __repr__

        trap = Trap()
        long_name = "long_" + "变量" * 60
        cp = recovery_copies.ReadCopyResult(
            values={
                "shared_items": [1, 2],
                "values": "user-values",
                "failed": "user-failed",
                "skipped": "user-skipped",
                "trap": trap,
                long_name: "long-val",
            },
            failed=[{"name": "broken", "reason": "missing module"}, {"name": trap, "reason": trap}],
            skipped=[{"name": "trial-checkpoint", "reason": "not in this kernel"}],
        )
        self.assertEqual(list(cp.keys()), ["values", "failed", "skipped"])
        self.assertEqual(list(cp), ["values", "failed", "skipped"])
        self.assertEqual(len(cp), 3)
        self.assertNotIn("shared_items", cp)
        self.assertIsNone(cp.get("shared_items"))
        self.assertEqual(cp.get("shared_items", "fallback"), "fallback")
        self.assertTrue(callable(cp.values))

        self.assertEqual(cp.value("shared_items"), [1, 2])
        self.assertEqual(cp["values"]["shared_items"], [1, 2])
        self.assertEqual(cp.value("values"), "user-values")
        self.assertEqual(cp.value("failed"), "user-failed")
        self.assertEqual(cp.value("skipped"), "user-skipped")
        self.assertIsInstance(cp["values"], dict)
        self.assertIsInstance(cp["failed"], list)
        self.assertIsInstance(cp["skipped"], list)
        self.assertIs(cp.value("trap"), trap)
        with self.assertRaisesRegex(TypeError, "variable name"):
            cp.value([])

        with self.assertRaises(KeyError) as ctx:
            _ = cp["shared_items"]
        self.assertIn("cp.value('shared_items')", str(ctx.exception))
        self.assertIn("cp['values']['shared_items']", str(ctx.exception))

        with self.assertRaises(KeyError) as trap_ctx:
            _ = cp["trap"]
        self.assertIn("cp.value('trap')", str(trap_ctx.exception))

        with self.assertRaises(KeyError) as long_ctx:
            _ = cp[long_name]
        self.assertLess(len(str(long_ctx.exception).encode("utf-8")), 256)
        self.assertNotIn(long_name, str(long_ctx.exception))
        self.assertIn("cp.value(name)", str(long_ctx.exception))

        with self.assertRaises(KeyError) as absent_ctx:
            _ = cp["does_not_exist"]
        self.assertEqual(absent_ctx.exception.args, ("does_not_exist",))

        with self.assertRaises(KeyError) as failed_ctx:
            cp.value("broken")
        self.assertIn("failed", str(failed_ctx.exception))

        with self.assertRaises(KeyError) as skipped_ctx:
            cp.value("trial-checkpoint")
        self.assertIn("skipped", str(skipped_ctx.exception))

        json_view = recovery_copies.ReadCopyResult(
            values={"shared_items": [1, 2], "values": "v"}, failed=[], skipped=[]
        )
        self.assertEqual(json.loads(json.dumps(json_view))["values"]["values"], "v")
        self.assertEqual(calls, [])

        legacy_failed = recovery_copies.SaveCopyResult(
            copy_id=None,
            saved=[],
            skipped=[{"name": "old", "reason": "not in this kernel"}],
        )
        self.assertIn("not in this kernel", str(legacy_failed))
        self.assertIn("c.value(name)", str(json_view))


@unittest.skipIf(dill is None, "dill is an optional kernel dependency")
class RecoveryCopyFormat(unittest.TestCase):
    def test_existing_copy_layout_reads_into_an_independent_dictionary(self):
        core = Path(__file__).resolve().parents[1]
        paths = [str(core / "vendor/prime"), str(core / "src/python_repl_core/compat")]
        self.enterContext(patch.object(sys, "path", paths + sys.path))
        self.enterContext(patch.object(sys, "dont_write_bytecode", True))
        from rlm import repl
        from python_repl_core.snapshot_names import install_snapshot_names

        install_snapshot_names(dill._dill, legacy_underscore_aliases=False)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner = root / "owner"
        sibling = root / "sibling"
        copy_id = "1" * 32
        folder = owner / "copies" / copy_id
        folder.mkdir(parents=True)
        manifest = folder / "manifest.json"
        skipped = [{"name": "archived", "reason": "archived; explicitly unarchive it before saving a copy"}]
        rows = [3, 5]
        result = repl._snapshot_state({"rows": rows, "same": rows}, str(folder / "values.dill"), str(manifest),
                                      repl.DEFAULT_SNAPSHOT_MAX_BYTES, repl.DEFAULT_SNAPSHOT_MAX_VARIABLE_BYTES, False)
        self.assertEqual(result["saved"], ["rows", "same"])
        old = json.loads(manifest.read_text())
        old.update(copyId=copy_id, session=owner.name, skipped=skipped)
        manifest.write_text(json.dumps(old))

        self.assertEqual(recovery_copies.list_copies(owner), [copy_id])
        self.assertEqual(recovery_copies.list_copies(sibling), [])
        with self.assertRaises(FileNotFoundError):
            recovery_copies.read(sibling, copy_id)
        with patch.dict(vars(sys.modules["__main__"]), {"rows": "existing live value"}):
            restored = recovery_copies.read(owner, copy_id)
            self.assertEqual(restored.source_copy_id, copy_id)
            self.assertIn(copy_id, str(restored))
            self.assertEqual(restored["failed"], [])
            self.assertEqual(restored["skipped"], skipped)
            self.assertIs(restored["values"]["rows"], restored["values"]["same"])
            restored["values"]["rows"].append(8)
            self.assertEqual(recovery_copies.read(owner, copy_id)["values"]["rows"], [3, 5])
            self.assertEqual(vars(sys.modules["__main__"])["rows"], "existing live value")
        old["session"] = sibling.name
        manifest.write_text(json.dumps(old))
        self.assertEqual(recovery_copies.list_copies(owner), [])
        with self.assertRaises(ValueError):
            recovery_copies.read(owner, copy_id)
        with self.assertRaises(FileNotFoundError):
            recovery_copies.read(owner, "2" * 32)
        with patch.dict(vars(sys.modules["__main__"]), {"rows": [3, 5]}):
            missing_only = recovery_copies.save(owner, ("trial-checkpoint",))
            self.assertIsNone(missing_only["copy_id"])
            self.assertIn("No copy saved.", str(missing_only))
            self.assertIn("not in this kernel", str(missing_only))
            self.assertIn("existing live variable", str(missing_only))
            partial = recovery_copies.save(owner, ("rows", "trial-checkpoint"))
            self.assertIsNotNone(partial["copy_id"])
            self.assertEqual(partial["saved"], ["rows"])
            self.assertIn("not in this kernel", partial["skipped"][0]["reason"])
            self.assertEqual(recovery_copies.read(owner, partial["copy_id"]).value("rows"), [3, 5])
