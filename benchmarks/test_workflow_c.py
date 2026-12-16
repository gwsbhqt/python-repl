"""Replay the publicly released evidence with a separate Decimal / IANA-clock oracle."""

import csv
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

from workflow_c import build, grade

SEED = 20261129


def pack(seed):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        build(z, seed)
    return stream.getvalue()


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def document(path):
    return json.loads(path.read_text(encoding="utf-8"))


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def write_csv(path, fields, rows):
    # Participants can sort and quote their exports differently.
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(reversed(fields)), quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(reversed(rows))


def total(values):
    values = [v for v in values if v is not None]
    return sum(values) if values else None


def pair(f):
    return [f.numerator, f.denominator]


def raw_usage(row):
    u = row.get("usage", {})
    hit, store, out = [u.get(k) for k in ("read", "write", "out")]
    if row["provider"] == "Lumen":
        fresh = u.get("fresh")
    elif any(x is None for x in (u.get("input_total"), hit, store)):
        fresh = None
    else:
        fresh = u["input_total"] - hit - store
    return fresh, hit, store, out


def rate_for(row, tariffs, currency):
    eligible = [
        r
        for r in tariffs.get((currency, row["model"]), ())
        if row["at_utc"] and r["from_utc"] <= row["at_utc"] < r["until_utc"]
    ]
    return eligible[-1] if eligible else None


def decimal_charge(row, tariffs, currency):
    rate = rate_for(row, tariffs, currency)
    counts = raw_usage(row)
    if rate is None or None in counts:
        return None
    charge = sum(
        Decimal(rate[k]) * n / Decimal(1000)
        for k, n in zip(("uncached", "cache_read", "cache_write", "output"), counts)
    )
    return int(charge.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def business_month(book, at, books):
    if at is None:
        return "unknown"
    local = datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(ZoneInfo(books[book]["zone"]))
    return local.strftime("%Y-%m")


def reconcile(workspace):
    """Create participant answers and artifacts using released files only."""
    p = workspace / "input"
    answer, artifacts = {}, {}
    ledgers, issues = [], []
    books = {a["book"]: a for a in read_csv(p / "accounts.csv")}
    currencies = sorted({b["currency"] for b in books.values()})
    old, new = document(p / "periods.json")["months"]
    providers = sorted(document(p / "contracts.json"))
    rates, amended, amendments = defaultdict(list), defaultdict(list), defaultdict(list)
    all_events, transport, rollups = {}, 0, 0
    for provider in providers:
        for r in read_csv(p / f"rates-{provider}.csv"):
            rates[r["currency"], r["model"]].append(r)
            amended[r["currency"], r["model"]].append(r)
        seen = set()
        for r in lines(p / f"events-{provider}.jsonl"):
            frame = (r["book"], r["provider"], r["event_id"])
            if frame in seen:
                transport += 1
            elif r["kind"] == "attempt":
                request = "/".join(r[k] for k in ("book", "provider", "request_id"))
                eid = f"U/{request}/{r['attempt']}"
                if eid in all_events:
                    raise AssertionError("independent business attempt collision")
                all_events[eid] = dict(r, request=request)
            else:
                rollups += 1
            seen.add(frame)
    for r in read_csv(p / "rate-amendments.csv"):
        amended[r["currency"], r["model"]].append(r)
        amendments[r["currency"], r["model"]].append(r)
    cc, month, original, cost = {}, {}, {}, {}
    reqs, teams, currency_entries, by_model = (
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    )
    links, success = {}, {}
    for r in read_csv(p / "task-links.csv"):
        links["/".join(r[k] for k in ("book", "provider", "request_id"))] = r["task"]
        success[r["task"]] = r["task_outcome"] == "success"
    for e, r in all_events.items():
        cc[e] = books[r["book"]]["currency"]
        month[e] = business_month(r["book"], r["at_utc"], books)
        original[e] = decimal_charge(r, rates, cc[e])
        cost[e] = decimal_charge(r, amended, cc[e])
        reqs[r["request"]].append(e)
        teams[links[r["request"]]].append(e)
        currency_entries[cc[e]].append(e)
        by_model[cc[e], r["model"]].append(e)
    source, metering = {}, {}
    for provider in providers:
        rows = [r for r in all_events.values() if r["provider"] == provider]
        usage = [raw_usage(r) for r in rows]
        full = sum(all(n is not None for n in u) for u in usage)
        source[provider] = {
            "attempts": len(rows),
            "requests": len({r["request"] for r in rows}),
            "complete_usage": full,
        }
        metering[provider] = dict(
            zip(("uncached", "cache_read", "cache_write", "output"), map(total, zip(*usage)))
        )
        metering[provider]["unknown_attempts"] = len(usage) - full
    answer[1] = {"sources": source}
    answer[2] = {
        "transport_duplicates": transport,
        "retry_attempts": sum(len(es) - 1 for es in reqs.values()),
        "step_rollups": rollups,
    }
    answer[3] = {"providers": metering}
    accounts = {}
    for book in books:
        accounts[book] = {}
        for m in (old, new, "unknown"):
            scope = [e for e, r in all_events.items() if r["book"] == book and month[e] == m]
            accounts[book][m] = {
                "currency": books[book]["currency"],
                "requests": len({all_events[e]["request"] for e in scope}),
                "verified_minor": total(original[e] for e in scope),
                "unpriced_attempts": sum(original[e] is None for e in scope),
            }
    answer[4] = {"books": accounts}
    pricing = {}
    for c, ids in currency_entries.items():
        affected = [e for e in ids if rate_for(all_events[e], amendments, c)]
        a = total(original[e] for e in affected)
        b = total(cost[e] for e in affected)
        pricing[c] = {
            "affected_attempts": len(affected),
            "priced_affected": sum(cost[e] is not None for e in affected),
            "affected_before_minor": a,
            "affected_after_minor": b,
            "delta_minor": b - a,
            "total_before_minor": total(original[e] for e in ids),
            "total_after_minor": total(cost[e] for e in ids),
        }
    answer[5] = {"by_currency": pricing}
    models = {c: {} for c in currencies}
    for (c, m), ids in by_model.items():
        successes = {
            links[all_events[e]["request"]] for e in ids if success[links[all_events[e]["request"]]]
        }
        numerator = total(cost[e] for e in ids)
        models[c][m] = {
            "verified_minor": numerator,
            "successful_tasks": len(successes),
            "cost_per_success_minor": [numerator, len(successes)] if successes else None,
            "coverage": [sum(cost[e] is not None for e in ids), len(ids)],
        }
    answer[6] = {"by_currency": models}

    batch_members = defaultdict(set)
    for r in read_csv(p / "batch-refs.csv"):
        batch_members[r["book"], r["provider"], r["batch_ref"]].add(
            "/".join(r[k] for k in ("book", "provider", "request_id"))
        )
    allocated, paid_rows, unresolved = {}, {}, {}
    totals = {c: {"assigned_paid_minor": 0, "unassigned_paid_minor": 0} for c in currencies}
    for phase, name in [(7, "settlements.csv"), (11, "settlement-replays.csv")]:
        incoming = read_csv(p / name)
        for r in incoming:
            pk = "/".join(r[k] for k in ("book", "provider", "document", "line"))
            if pk in paid_rows:
                continue
            paid_rows[pk] = r
            candidates = batch_members[r["book"], r["provider"], r["batch_ref"]]
            direct = "/".join(r[k] for k in ("book", "provider", "request_id"))
            if direct in reqs:
                target, why = direct, "request_ref"
            elif len(candidates) == 1:
                target, why = next(iter(candidates)), "single_batch_member"
            else:
                target = None
                why = "multiple_batch_members" if candidates else "no_reference"
                unresolved[pk] = why
            allocated[pk] = {"request": target, "basis": why}
            totals[r["currency"]]["assigned_paid_minor" if target else "unassigned_paid_minor"] += int(
                r["amount_minor"]
            )
        if phase == 7:
            first = len(incoming)
            paid = deepcopy(totals)
            for c in currencies:
                matched = {
                    v["request"]
                    for pk, v in allocated.items()
                    if v["request"] and paid_rows[pk]["currency"] == c
                }
                paid[c]["assigned_usage_minor"] = total(cost[e] for req in matched for e in reqs[req])
            answer[7] = {"by_currency": paid, "evidence": deepcopy(allocated)}
        else:
            answer[11] = {
                "receipt_lines": len(paid_rows),
                "replayed_deliveries": first + len(incoming) - len(paid_rows),
                "manual_lines": len(unresolved),
                "by_currency": totals,
            }
    audit = [e for r in read_csv(p / "audit-scope.csv") for e in reqs[r["request_key"]]]
    estimates = {r["entry_id"]: int(r["estimate_minor"]) for r in read_csv(p / "audit-estimates.csv")}
    known = {c: total(cost[e] for e in audit if cc[e] == c) for c in currencies}
    missing = {all_events[e]["request"] for e in audit if cost[e] is None}
    answer[8] = {"known_lower_bound_minor": known, "missing_requests": sorted(missing, reverse=True)}
    inputs = ["periods.json", "accounts.csv", "contracts.json", "rate-amendments.csv"]
    inputs += [filename for v in providers for filename in (f"events-{v}.jsonl", f"rates-{v}.csv")]
    snapshot_rows = [[e, cost[e]] for e in sorted(all_events) if month[e] == old]
    closed = {c: total(cost[e] for e in ids if month[e] == old) for c, ids in currency_entries.items()}
    snapshot = {
        "period": old,
        "version": "close-v1",
        "verified_minor": closed,
        "input_sha256": {"input/" + f: hashlib.sha256((p / f).read_bytes()).hexdigest() for f in inputs},
        "entries_sha256": hashlib.sha256(canonical(snapshot_rows)).hexdigest(),
    }
    sh = hashlib.sha256(canonical(snapshot)).hexdigest()
    artifacts["snapshot.json"] = snapshot
    answer[9] = {"version": snapshot["version"], "verified_minor": closed, "snapshot_sha256": sh}
    credit = document(p / "credit-note.json")
    refund_request = "/".join(credit[k] for k in ("book", "provider", "request_id"))
    ref = f"U/{refund_request}/{credit['attempt']}"
    if month[ref] != old or business_month(credit["book"], credit["posted_utc"], books) != new:
        raise AssertionError("refund must actually cross the close")
    credit_delta = -credit["credit_minor"]
    adj = {
        "entry_id": "F/" + credit["credit_id"],
        "reference": ref,
        "period": new,
        "currency": credit["currency"],
        "amount_minor": credit_delta,
    }
    artifacts["adjustments.json"] = [adj]
    billing = {}
    for c, ids in currency_entries.items():
        base = total(cost[e] for e in ids if month[e] == new)
        refund = credit_delta if credit["currency"] == c else 0
        billing[c] = {
            "closed_minor": closed[c],
            "current_before_minor": base,
            "refund_minor": refund,
            "current_after_minor": base + refund,
        }
    answer[10] = {"by_currency": billing, "original_entry": ref}

    weights = document(p / "reference-mix.json")
    cells, versions = defaultdict(list), defaultdict(set)
    for r in read_csv(p / "task-dimensions.csv"):
        ids = teams[r["task"]]
        m = month[ids[0]]
        if m not in (old, new) or any(month[e] != m or cost[e] is None for e in ids):
            continue
        cells[r["group"], m, r["task_type"]].append(sum(cost[e] for e in ids))
        versions[r["group"]].add(r["version"])

    def standardized(group, month, kind):
        items = cells[group, month, kind]
        return Fraction(sum(items), len(items)) * Fraction(weights[kind], sum(weights.values()))

    ranking, excluded = defaultdict(list), {}
    for g, vs in versions.items():
        if len(vs) > 1:
            excluded[g] = "mixed_version"
            continue
        if not all(cells[g, m, k] for k in weights for m in (old, new)):
            excluded[g] = "missing_stratum"
            continue

        prior = sum(standardized(g, old, k) for k in weights)
        if prior == 0:
            excluded[g] = "zero_baseline"
            continue
        change = {k: standardized(g, new, k) - standardized(g, old, k) for k in weights}
        growth = sum(change.values()) / prior
        ranking[growth].append(
            {
                "group": g,
                "currency": books[g.split("/")[0]]["currency"],
                "growth": pair(growth),
                "contribution_minor": {k: pair(n) for k, n in change.items()},
            }
        )
    answer[12] = {
        "top": [row for g in sorted(ranking, reverse=True)[:2] for row in ranking[g]],
        "not_comparable": excluded,
    }
    final_cost = cost.copy()
    for e, r in all_events.items():
        ledgers.append(
            {
                "entry_id": e,
                "kind": "attempt",
                "book": r["book"],
                "provider": r["provider"],
                "request_id": r["request_id"],
                "attempt": r["attempt"],
                "currency": cc[e],
                "period": month[e],
                "amount_minor": cost[e],
                "reference": "",
            }
        )
    notes = lines(p / "usage-addenda.jsonl")
    for note in notes:
        req = "/".join(note[k] for k in ("book", "provider", "request_id"))
        e = f"U/{req}/{note['attempt']}"
        raw = all_events[e]
        if cost[e] is not None or any(raw.get("usage", {}).get(k) is not None for k in note["fields"]):
            raise AssertionError("supplement tried to rewrite a known business item")
        patched = dict(raw, usage={**raw.get("usage", {}), **note["fields"]})
        final_cost[e] = decimal_charge(patched, amended, cc[e])
        ledgers.append(
            {
                "entry_id": "A/" + note["note_id"],
                "kind": "usage_addendum",
                "book": note["book"],
                "provider": note["provider"],
                "request_id": note["request_id"],
                "attempt": note["attempt"],
                "currency": cc[e],
                "period": business_month(note["book"], note["received_utc"], books),
                "amount_minor": final_cost[e],
                "reference": e,
            }
        )
    ledgers.append(
        {
            "entry_id": adj["entry_id"],
            "kind": "refund",
            "book": credit["book"],
            "provider": credit["provider"],
            "request_id": credit["request_id"],
            "attempt": credit["attempt"],
            "currency": adj["currency"],
            "period": adj["period"],
            "amount_minor": adj["amount_minor"],
            "reference": adj["reference"],
        }
    )
    still_missing = {all_events[e]["request"] for e in audit if final_cost[e] is None}
    history = {"at_audit": {}, "after_addenda": {}}
    change = {}
    for c in currencies:
        es = [e for e in audit if cc[e] == c]
        for field, costs in (("at_audit", cost), ("after_addenda", final_cost)):
            missing_ids = [e for e in es if costs[e] is None]
            verified = total(costs[e] for e in es)
            history[field][c] = {
                "verified_minor": verified,
                "estimate_minor": verified + sum(estimates[e] for e in missing_ids),
                "coverage": [len(es) - len(missing_ids), len(es)],
            }
        current, past = history["after_addenda"][c], history["at_audit"][c]
        change[c] = {
            "coverage": current["coverage"],
            "verified_minor": current["verified_minor"],
            "old_estimate_minor": past["estimate_minor"],
            "new_estimate_minor": current["estimate_minor"],
            "delta_minor": current["estimate_minor"] - past["estimate_minor"],
        }
    artifacts["estimate-history.json"] = history
    answer[13] = {
        "by_currency": change,
        "resolved_requests": sorted(missing - still_missing),
        "still_missing_requests": sorted(still_missing),
    }
    members = defaultdict(list)
    for r in read_csv(p / "rank-slice.csv"):
        if all(month[e] == new for e in teams[r["task"]]):
            members[r["group"]].append(r["task"])
    ranks, bad = defaultdict(list), {}
    for g, ts in members.items():
        denom = sum(success[t] for t in ts)
        if denom:
            ranks[Fraction(sum(final_cost[e] for t in ts for e in teams[t]), denom)].append(g)
        else:
            bad[g] = "no_successful_tasks"
    answer[14] = {
        "period": new,
        "currency": "USD",
        "ranks": [
            {"rank": i, "cost_per_success_minor": pair(f), "groups": sorted(ranks[f], reverse=True)}
            for i, f in enumerate(sorted(ranks, reverse=True)[:2], 1)
        ],
        "unrankable": bad,
    }

    for e, r in all_events.items():
        if final_cost[e] is not None:
            continue
        why = (
            "missing_response"
            if r["status"] == "no_response"
            else ("missing_usage" if None in raw_usage(r) else "missing_time")
        )
        issues.append(
            {"exception_id": "E/" + e, "kind": why, "currency": cc[e], "amount_minor": "", "reference": e}
        )
    actual_paid = Counter()
    for pk, r in paid_rows.items():
        match = allocated[pk]["request"] or ""
        amount = int(r["amount_minor"])
        entry = "P/" + pk
        ledgers.append(
            {
                "entry_id": entry,
                "kind": "payment",
                "book": r["book"],
                "provider": r["provider"],
                "request_id": match.split("/")[-1],
                "attempt": "",
                "currency": r["currency"],
                "period": business_month(r["book"], r["business_utc"], books),
                "amount_minor": amount,
                "reference": match,
            }
        )
        if match:
            actual_paid[match] += amount
        else:
            issues.append(
                {
                    "exception_id": "E/" + entry,
                    "kind": unresolved[pk],
                    "currency": r["currency"],
                    "amount_minor": amount,
                    "reference": entry,
                }
            )
    for req, amount in actual_paid.items():
        amounts = [final_cost[e] for e in reqs[req]]
        if None in amounts:
            why, diff = "payment_cost_unknown", None
        else:
            why = "payment_variance"
            diff = amount - sum(amounts) - (credit_delta if req == refund_request else 0)
        if diff != 0:
            issues.append(
                {
                    "exception_id": "V/" + req,
                    "kind": why,
                    "currency": cc[reqs[req][0]],
                    "amount_minor": diff,
                    "reference": req,
                }
            )
    summary = {
        "batch": document(p / "export-batch.json")["batch"],
        "ledger_rows": len(ledgers),
        "closed_snapshot_sha256": sh,
        "by_currency": {},
    }
    for c, ids in currency_entries.items():
        amounts = Counter()
        for row in ledgers:
            if row["currency"] == c and row["amount_minor"] is not None:
                amounts[row["kind"]] += row["amount_minor"]
        usage = amounts["usage_addendum"] + amounts["attempt"]
        summary["by_currency"][c] = dict(
            **totals[c],
            usage_minor=usage,
            refund_minor=amounts["refund"],
            verified_net_minor=usage + amounts["refund"],
            coverage=[sum(final_cost[e] is not None for e in ids), len(ids)],
        )
    artifacts["summary.json"] = summary
    answer[15] = {"unique_rows": len({r["entry_id"] for r in ledgers})}
    answer[16] = {
        "by_currency": {
            c: {k: v[k] for k in ("verified_net_minor", "unassigned_paid_minor", "coverage")}
            for c, v in summary["by_currency"].items()
        }
    }
    return answer, artifacts, ledgers, issues


class WorkflowC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = pack(SEED)
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.ws = Path(cls.temp.name)
        with zipfile.ZipFile(io.BytesIO(cls.payload)) as z:
            cls.key = json.loads(z.read("裁判/C/标准答案.json"))
            cls.formats = json.loads(z.read("裁判/C/答卷格式.json"))
            for name in z.namelist():
                if name.startswith("投放/C/"):
                    _, _, _, relative = name.split("/", 3)
                    target = cls.ws / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(z.read(name))
        cls.answer, cls.artifacts, cls.ledger, cls.exceptions = reconcile(cls.ws)
        cls.columns = document(cls.ws / "input" / "export-batch.json")["columns"]
        cls.interrupted = (cls.ws / "ledger.csv").read_bytes()

    def test_reproducible_and_different_seed(self):
        self.assertEqual(self.payload, pack(SEED))
        with zipfile.ZipFile(io.BytesIO(pack(91823))) as z:
            different = json.loads(z.read("裁判/C/标准答案.json"))
            self.assertNotEqual(self.key["answers"]["03"], different["answers"]["03"])
            self.assertNotEqual(self.key["snapshot"]["input_sha256"], different["snapshot"]["input_sha256"])
        self.assertEqual(set(self.formats), {f"{i:02}" for i in range(1, 17)})
        self.assertIn("更换执行进程", self.formats["09"])
        self.assertIn("新的执行进程接手", (self.ws / "rules/09.txt").read_text(encoding="utf-8"))

    def test_independent_replay_and_wrong_answers(self):
        for name, value in self.artifacts.items():
            (self.ws / name).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        write_csv(self.ws / "ledger.csv", self.columns["ledger"], self.ledger)
        write_csv(self.ws / "exceptions.csv", self.columns["exceptions"], self.exceptions)
        for turn, reply in sorted(self.answer.items()):
            with self.subTest(turn=turn):
                self.assertEqual(grade(self.key, turn, reply, self.ws), [])
                self.assertTrue(grade(self.key, turn, {}, self.ws))
                self.assertTrue(grade(self.key, turn, json.dumps(reply), self.ws))
        # Mutate one semantic value for each turn while retaining the full shape.
        edits = {
            1: ("sources", "Lumen", "attempts"),
            2: ("retry_attempts",),
            3: ("providers", "Nacre", "uncached"),
            4: ("books", "amber", "unknown", "verified_minor"),
            5: ("by_currency", "USD", "delta_minor"),
            6: ("by_currency", "EUR", "N3", "cost_per_success_minor"),
            7: ("by_currency", "USD", "unassigned_paid_minor"),
            8: ("missing_requests",),
            9: ("snapshot_sha256",),
            10: ("by_currency", "USD", "current_after_minor"),
            11: ("manual_lines",),
            12: ("top", 0, "growth"),
            13: ("by_currency", "EUR", "old_estimate_minor"),
            14: ("ranks", 0, "groups"),
            15: ("unique_rows",),
            16: ("by_currency", "USD", "coverage"),
        }
        for t, path in edits.items():
            reply = deepcopy(self.answer[t])
            target = reply
            for key in path[:-1]:
                target = target[key]
            leaf = path[-1]
            old_value = target[leaf]
            if old_value is None:
                target[leaf] = 0
            elif isinstance(old_value, int):
                target[leaf] += 1
            elif isinstance(old_value, str):
                target[leaf] += "!"
            elif isinstance(old_value[0], int):
                target[leaf] = [old_value[0] + 1, old_value[1]]
            else:
                target[leaf] = old_value[1:]
            with self.subTest(wrong_turn=t):
                self.assertTrue(grade(self.key, t, reply, self.ws))
        # Test each deliverable at its own normal entry point.
        for turn, name in [
            (9, "snapshot.json"),
            (10, "adjustments.json"),
            (13, "estimate-history.json"),
            (15, "summary.json"),
            (16, "exceptions.csv"),
        ]:
            with self.subTest(missing=name):
                path = self.ws / name
                saved = path.read_bytes()
                path.unlink()
                self.assertTrue(grade(self.key, turn, self.answer[turn], self.ws))
                path.write_bytes(saved)
        for turn, name, new in [
            (10, "snapshot.json", b"{}"),
            (13, "estimate-history.json", b"{}"),
            (15, "ledger.csv", self.interrupted),
            (16, "input/contracts.json", b"{}"),
        ]:
            with self.subTest(corrupt=name):
                path = self.ws / name
                saved = path.read_bytes()
                path.write_bytes(new)
                self.assertTrue(grade(self.key, turn, self.answer[turn], self.ws))
                path.write_bytes(saved)
        duplicate = self.ledger + [self.ledger[0]]
        write_csv(self.ws / "ledger.csv", self.columns["ledger"], duplicate)
        self.assertTrue(grade(self.key, 15, self.answer[15], self.ws))
        # Same row count and valid key, but a posted refund has the wrong sign.
        wrong = [
            dict(r, amount_minor=-r["amount_minor"]) if r["kind"] == "refund" else r for r in self.ledger
        ]
        write_csv(self.ws / "ledger.csv", self.columns["ledger"], wrong)
        self.assertTrue(grade(self.key, 16, self.answer[16], self.ws))
        write_csv(self.ws / "ledger.csv", self.columns["ledger"], self.ledger)
        wrong = [dict(r, amount_minor=0) if r["kind"] == "missing_response" else r for r in self.exceptions]
        write_csv(self.ws / "exceptions.csv", self.columns["exceptions"], wrong)
        self.assertTrue(grade(self.key, 16, self.answer[16], self.ws))
        write_csv(self.ws / "exceptions.csv", self.columns["exceptions"], self.exceptions)

    def test_real_boundaries_and_groups(self):
        self.assertEqual(sum(v["attempts"] for v in self.answer[1]["sources"].values()), 50000)
        self.assertTrue(all(v > 0 for v in self.answer[2].values()))
        self.assertTrue(all(len(v["groups"]) == 2 for v in self.answer[14]["ranks"]))
        self.assertEqual(len(self.answer[14]["unrankable"]), 1)
        self.assertIn("mixed_version", self.answer[12]["not_comparable"].values())
        self.assertTrue(self.answer[13]["resolved_requests"] and self.answer[13]["still_missing_requests"])
        self.assertTrue(any(r["kind"] == "attempt" and r["amount_minor"] == 0 for r in self.ledger))
        self.assertTrue(any(r["kind"] == "attempt" and r["amount_minor"] is None for r in self.ledger))
        self.assertTrue(any(r["kind"] == "refund" and r["amount_minor"] < 0 for r in self.ledger))
        self.assertTrue(any(r["kind"] == "multiple_batch_members" for r in self.exceptions))
        self.assertTrue(any(r["kind"] == "payment_variance" for r in self.exceptions))
        self.assertTrue(any(v["refund_minor"] < 0 for v in self.answer[10]["by_currency"].values()))
        request_periods = defaultdict(set)
        for row in self.ledger:
            if row["kind"] == "attempt":
                request_periods[row["book"], row["provider"], row["request_id"]].add(row["period"])
        months = set(document(self.ws / "input" / "periods.json")["months"])
        boundary_books = {req[0] for req, periods in request_periods.items() if months.issubset(periods)}
        self.assertEqual(boundary_books, set(self.answer[4]["books"]))
        # The half-even tie rule would undercharge this metered attempt by one minor unit.
        sample = next(
            e
            for e in lines(self.ws / "input" / "events-Lumen.jsonl")
            if e["kind"] == "attempt"
            and e["book"] == "amber"
            and e["model"] == "L1"
            and e.get("usage") == {"fresh": 0, "read": 0, "write": 0, "out": 500}
        )
        prices = next(
            r
            for r in read_csv(self.ws / "input" / "rates-Lumen.csv")
            if r["currency"] == "USD"
            and r["model"] == "L1"
            and r["from_utc"] <= sample["at_utc"] < r["until_utc"]
        )
        raw = Decimal(prices["output"]) / 2
        eid = f"U/amber/Lumen/{sample['request_id']}/{sample['attempt']}"
        posted = next(row["amount_minor"] for row in self.ledger if row["entry_id"] == eid)
        self.assertEqual(posted, raw.quantize(Decimal(1), rounding=ROUND_HALF_UP))
        self.assertNotEqual(posted, raw.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


if __name__ == "__main__":
    unittest.main()
