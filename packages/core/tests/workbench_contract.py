"""Executed as cells in both workbenches, with a real host restart between checks."""

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING or sys.version_info < (3, 14):
    from collections.abc import Sequence as ContractSequence

contract_basket = ["saved"]


def contract_count(items: ContractSequence[str]) -> int:
    return len(items)


def contract_total():
    return len(contract_basket)


def make_legacy_receipt(receipt_type):
    from types import FunctionType

    old_rows = ["first", "second", "third"]
    old_globals = {"__name__": "__main__", "contract_basket": old_rows}
    old_function = FunctionType(contract_total.__code__, old_globals, contract_total.__name__)
    return receipt_type(values={"contract_basket": old_rows, "contract_total": old_function}, failed=[], skipped=[])


async def check_before_restart(workbench, *, plain_legacy_receipt):
    class ClosedHandle:
        @property
        def __class__(self):
            raise RuntimeError("handle is closed")

    globals()["contract_count_handle"] = ClosedHandle()
    try:
        functions = await workbench.helpers("CONTRACT_COUNT")
    finally:
        del globals()["contract_count_handle"]
    entries = functions["items"] if isinstance(functions, dict) else functions
    assert [item["name"] for item in entries] == ["contract_count"]
    assert contract_count(["one", "two"]) == 2

    assert (await workbench.preview([1, 2]))["text"] == "[1, 2]"
    iterator = iter([7, 9])
    await workbench.preview(iterator)
    await workbench.size(iterator)
    assert next(iterator) == 7
    huge = await workbench.size(10**5000, details=True)
    assert huge["status"] == "unknown" and huge["chars"] is None
    sample = ["文字", 2]
    detail = await workbench.size(sample, details=True)
    assert set(detail) == {"type", "length", "chars", "over_budget", "budget", "status", "advice"}
    assert detail["length"] == 2 and detail["chars"] == len(repr(sample))
    assert detail["status"] == "exact" and detail["over_budget"] is False
    small_budget = await workbench.size(sample, details=True, budget=2)
    assert small_budget["status"] == "over_budget" and small_budget["over_budget"] is True

    receipt = await workbench.save_copy("contract_basket", "contract_total")
    copy_id = receipt["copy_id"]
    result = await workbench.read_copy(copy_id)
    assert result.source_copy_id == copy_id
    detail = await workbench.size(result, details=True)
    assert detail["length"] == len(result) and detail["chars"] == len(repr(result))
    values = result["values"]
    copied_rows = result.value("contract_basket")
    copied_count = result.value("contract_total")
    assert copied_rows is values["contract_basket"] and copied_count is values["contract_total"]
    contract_basket.append("live")
    copied_rows.extend(["second", "third"])
    assert copied_count() == 3 and contract_total() == 2
    # DSH used a plain dict. AGY used its dict subclass without the later copy ID or scope marker.
    global legacy_receipt, legacy_total, ordinary_receipt
    legacy_receipt = make_legacy_receipt(dict if plain_legacy_receipt else type(result))
    legacy_total = legacy_receipt["values"]["contract_total"]
    ordinary_receipt = {"values": {"contract_basket": list(contract_basket), "contract_total": contract_total},
                        "failed": [], "skipped": []}
    return copy_id, copied_count, copied_rows


async def check_after_restart(workbench, copy_id, copied_count, copied_rows):
    assert "len" not in globals(), "using len inside a saved function created a user binding"
    legacy = legacy_receipt["values"]
    assert legacy["contract_total"] is legacy_total, "the old receipt and its alias diverged"
    assert legacy_total.__globals__["contract_basket"] is legacy["contract_basket"], "the old function lost its list"
    assert legacy_total() == 3
    contract_total.checked_after_restore = True
    assert ordinary_receipt["values"]["contract_total"] is contract_total, "the ordinary dict lost the original function"
    assert ordinary_receipt["values"]["contract_total"].checked_after_restore is True
    assert ordinary_receipt["values"]["contract_basket"] is not contract_basket
    assert contract_count(["one", "two"]) == 2
    assert copied_count.__globals__["contract_basket"] is copied_rows
    copied_rows.append("fourth")
    assert copied_count() == 4 and contract_total() == 2
    original = await workbench.read_copy(copy_id)
    assert original.value("contract_basket") == ["saved"] and original.value("contract_total")() == 1
