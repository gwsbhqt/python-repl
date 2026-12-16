"""Synthetic cross-provider reconciliation campaign. All published data is fictional."""

import csv
import hashlib
import io
import json
import random
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path

from bench_io import json_bytes, load_json, put_bytes

OLD, NEW = "2031-01", "2031-02"
MONTHS = (OLD, NEW)
CCYS = ("EUR", "USD")
# The named zones have these UTC offsets throughout both fixture months.
BOOKS = {
    "amber": ("USD", "America/New_York", -300),
    "birch": ("EUR", "Europe/Paris", 60),
    "cairn": ("USD", "Asia/Kolkata", 330),
    "dune": ("EUR", "America/Los_Angeles", -480),
}
MODELS = {"Lumen": ("L1", "L2"), "Nacre": ("N1", "N2", "N3")}
METERS = ("uncached", "cache_read", "cache_write", "output")
WIRE = {
    "Lumen": ("fresh", "read", "write", "out"),
    "Nacre": ("input_total", "read", "write", "out"),
}
RATE_SWITCH = "2031-02-08T07:00:00Z"
AMEND_START, AMEND_END = "2031-01-31T23:30:00Z", "2031-02-03T02:15:00Z"
RANK_LABELS = ("Auriga", "Balsa", "Clover", "Dahlia", "Elm", "Flint")
RANK_BUCKETS = ((0, 1), (2,), (3,), (4, 5), (6,), (7,))
RANK_UNITS = (9, 9, 9, 5, 5, 5, 2, 8)
WEIGHTS = {"brief": 3, "extended": 2}
LEDGER = (
    "entry_id",
    "kind",
    "book",
    "provider",
    "request_id",
    "attempt",
    "currency",
    "period",
    "amount_minor",
    "reference",
)
EXCEPTIONS = ("exception_id", "kind", "currency", "amount_minor", "reference")
RATE_FIELDS = ("provider", "model", "currency", "from_utc", "until_utc", *METERS)
PAY_FIELDS = (
    "book",
    "provider",
    "currency",
    "document",
    "line",
    "business_utc",
    "amount_minor",
    "request_id",
    "batch_ref",
    "delivery_id",
    "received_utc",
)


def compact(obj):
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def csv_bytes(fields, rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8")


def json_lines(rows):
    return b"".join(compact(row) + b"\n" for row in rows)


def utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def stamp(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def month_boundary(book):
    return utc("2031-02-01T00:00:00Z") - timedelta(minutes=BOOKS[book][2])


def period(book, instant):
    if not instant:
        return "unknown"
    local = utc(instant) + timedelta(minutes=BOOKS[book][2])
    return local.strftime("%Y-%m")


def request_key(row):
    return "/".join((row["book"], row["provider"], row["request_id"]))


def usage_id(row):
    return f"U/{request_key(row)}/{row['attempt']}"


def payment_key(row):
    return "/".join(row[k] for k in ("book", "provider", "document", "line"))


def ratio(n, d):
    if not d or n is None:
        return None
    f = Fraction(n, d)
    return [f.numerator, f.denominator]


def known_sum(values):
    known = [n for n in values if n is not None]
    return sum(known) if known else None


def metered(provider, wire):
    a, read, write, out = (wire.get(k) for k in WIRE[provider])
    if provider == "Nacre":
        a = None if None in (a, read, write) else a - read - write
    return a, read, write, out


def rate_tables(rng):
    original, amendments = [], []
    for provider, models in MODELS.items():
        for model in models:
            for ccy in CCYS:
                first = [rng.randint(3, 9), rng.randint(1, 3), rng.randint(8, 15), rng.randint(9, 21)]
                if (model, ccy) == ("L1", "USD"):
                    first[3] = rng.choice((9, 13, 17, 21))
                second = [first[0] + 2, first[1], first[2] - 1, first[3] + 3]
                for start, end, prices in (
                    ("2031-01-01T00:00:00Z", RATE_SWITCH, first),
                    (RATE_SWITCH, "2031-03-01T12:00:00Z", second),
                ):
                    original.append(
                        dict(
                            provider=provider,
                            model=model,
                            currency=ccy,
                            from_utc=start,
                            until_utc=end,
                            **dict(zip(METERS, prices)),
                        )
                    )
                if model == models[0]:
                    prices = [first[0] + 3, first[1] + 1, first[2] + 2, first[3] - 4]
                    amendments.append(
                        dict(
                            provider=provider,
                            model=model,
                            currency=ccy,
                            from_utc=AMEND_START,
                            until_utc=AMEND_END,
                            **dict(zip(METERS, prices)),
                        )
                    )
    return original, amendments


def tariff_index(rates):
    result = defaultdict(list)
    for row in rates:
        result[row["model"], row["currency"]].append(row)
    return result


def tariff(row, index):
    instant = row["at_utc"]
    if instant:
        for rate in reversed(index[row["model"], BOOKS[row["book"]][0]]):
            if rate["from_utc"] <= instant < rate["until_utc"]:
                return rate
    return None


def charge(row, index):
    prices = tariff(row, index)
    usage = metered(row["provider"], row.get("usage", {}))
    if prices is None or None in usage:
        return None
    numerator = sum(n * prices[k] for n, k in zip(usage, METERS))
    return (numerator + 500) // 1000


def make_events(rng):
    streams = {p: [] for p in MODELS}
    links, tasks, hidden = {}, {}, {}
    models = [(p, m) for p in MODELS for m in MODELS[p]]
    start = utc("2031-01-04T00:00:00Z")
    for bi, book in enumerate(BOOKS):
        boundary = month_boundary(book)
        for t in range(2500):
            task = f"{book}/T{t:04d}"
            provider, model = rng.choice(models)
            anchor = start + timedelta(seconds=rng.randrange(53 * 86400))
            # The ranking slice draws disjoint real tasks, including January distractors.
            ranked = book == "amber" and t < 14
            if ranked:
                provider, model = "Lumen", "L1"
                anchor = utc("2031-02-12T06:30:00Z" if t < 8 else "2031-01-14T06:30:00Z")
            elif 15 <= t < 27:
                provider, model = models[(0, 2)[t % 2]]
                edge = (boundary, utc(AMEND_START), utc(AMEND_END), utc(RATE_SWITCH))[(t - 15) // 3]
                anchor = edge + timedelta(seconds=(t - 15) % 3 - 1)
            elif t == 27:
                provider, model = "Lumen", "L1"
                anchor = utc("2031-01-20T12:00:00Z")
            elif t in (37, 38):
                anchor = utc("2031-01-16T12:00:00Z" if t == 37 else "2031-02-16T12:00:00Z")
            feb = anchor >= boundary
            task_type = "brief" if rng.randrange(10) < (8 if feb else 3) else "extended"
            version = "v2" if book == "birch" and model == "N1" and t % 2 else "v1"
            tasks[task] = {
                "task": task,
                "group": f"{book}/{model}",
                "task_type": task_type,
                "version": version,
            }
            failed = t == 7 if ranked else model == "N3" or rng.randrange(9) == 0
            extras = (0, 1, 2, 1)[t % 4]
            retry_slot = 0 if t == 15 else rng.randrange(4)
            for slot in range(4):
                req = f"R{4 * t + slot:05d}"
                request = f"{book}/{provider}/{req}"
                links[request] = task
                count = 1 + (extras if retry_slot == slot else 0)
                records = []
                for seq in range(1, count + 1):
                    offset = slot * 2 + seq - 1
                    at = stamp(anchor + timedelta(seconds=offset))
                    state = "failed" if failed or seq < count else "ok"
                    scale = (1 if task_type == "brief" else 3) * (1 + int(feb and model in ("L2", "N2")))
                    vals = [
                        rng.randrange(90, 3200) * scale,
                        rng.randrange(0, 620),
                        rng.randrange(0, 440),
                        rng.randrange(20, 1600) * scale,
                    ]
                    if ranked:
                        vals = (
                            [1000 * (RANK_UNITS[t] if t < 8 else 31), 0, 0, 0]
                            if not slot and seq == 1
                            else [0] * 4
                        )
                    elif t == 27 and slot == 0 and seq == 1:
                        vals = [0, 0, 0, 500]
                    if provider == "Nacre":
                        vals[0] += vals[1] + vals[2]
                    full = dict(zip(WIRE[provider], vals))
                    event = {
                        "book": book,
                        "provider": provider,
                        "event_id": f"e-{req}-{seq}",
                        "kind": "attempt",
                        "request_id": req,
                        "attempt": seq,
                        "model": model,
                        "at_utc": at,
                        "status": state,
                        "usage": full.copy(),
                    }
                    # Deliberate partial returns include missing and explicit null fields.
                    if t >= 30 and (rng.randrange(270) == 0 or (t in (37, 38) and slot == 0)):
                        missing = rng.sample(list(full), rng.randint(1, 2))
                        for field in missing:
                            if rng.getrandbits(1):
                                event["usage"][field] = None
                            else:
                                del event["usage"][field]
                    if (
                        t >= 30
                        and t not in (37, 38)
                        and (rng.randrange(2400) == 0 or (t == 41 and slot == 2))
                    ):
                        event["at_utc"] = None
                    if bi == 0 and t == 43 and slot == 1 and seq == count:
                        event.pop("usage")
                        event["status"] = "no_response"
                        event["at_utc"] = at
                    if event.get("usage") != full:
                        hidden[usage_id(event)] = full
                    records.append(event)
                    streams[provider].append(event)
                    if rng.randrange(65) == 0:
                        streams[provider].append(dict(event))
                if len(records) >= 2 and t % 7 == 0:
                    for step in range(1, len(records) + 1):
                        covered = records[:step]
                        totals = {
                            k: known_sum(e.get("usage", {}).get(k) for e in covered) for k in WIRE[provider]
                        }
                        streams[provider].append(
                            {
                                "kind": "step_total",
                                "book": book,
                                "provider": provider,
                                "event_id": f"s-{req}-{step}",
                                "request_id": req,
                                "step": step,
                                "covers": [e["event_id"] for e in covered],
                                "usage": totals,
                            }
                        )
    for stream in streams.values():
        rng.shuffle(stream)
    return streams, links, tasks, hidden


def rollup_events(streams):
    events, duplicate, totals = {}, 0, 0
    for stream in streams.values():
        seen = set()
        for row in stream:
            identity = (row["book"], row["event_id"])
            if identity in seen:
                duplicate += 1
                continue
            seen.add(identity)
            if row["kind"] == "step_total":
                totals += 1
            else:
                events[usage_id(row)] = row
    return events, duplicate, totals


def make_payments(rng, by_request):
    first, later, batches = [], [], {}
    for i, book in enumerate(BOOKS):
        ccy = BOOKS[book][0]
        keys = sorted(r for r in by_request if r.startswith(book + "/"))
        # Repeated receipt and request labels in different books are intentional.
        direct = next(r for r in keys if r.endswith("/R00000"))
        _, provider, req = direct.split("/")
        peers = [r for r in keys if r.split("/")[1] == provider and r != direct]
        one = rng.choice(peers)
        many = rng.sample(peers, 3)
        batches[book, provider, "single"] = [one]
        batches[book, provider, "shared"] = many
        for j, (doc, line, ref, batch) in enumerate(
            (
                ("D17", "a", req, ""),
                ("D17", "b", "", "single"),
                ("D21", "a", "", "shared"),
                ("D22", "a", "", ""),
                ("D25", "a", req, ""),
                ("D26", "a", "", "shared"),
            )
        ):
            row = {
                "book": book,
                "provider": provider,
                "currency": ccy,
                "document": doc,
                "line": line,
                "business_utc": "2031-02-18T12:00:00Z",
                "amount_minor": rng.randrange(55, 400),
                "request_id": ref,
                "batch_ref": batch,
                "delivery_id": f"{book}-{j}",
                "received_utc": "2031-02-19T10:00:00Z",
            }
            (first if j < 4 else later).append(row)
            if j in (0, 2, 4):
                later.append(
                    dict(row, delivery_id=f"redeliver-{i}-{j}", received_utc="2031-02-22T09:00:00Z")
                )
    rng.shuffle(first)
    rng.shuffle(later)
    return first, later, batches


def allocate(rows, by_request, batches):
    receipts, evidence = {}, {}
    for row in rows:
        key = payment_key(row)
        if key in receipts:
            continue
        receipts[key] = row
        direct = request_key(row)
        batch = batches.get((row["book"], row["provider"], row["batch_ref"]), [])
        if row["request_id"] and direct in by_request:
            target, basis = direct, "request_ref"
        elif len(batch) == 1:
            target, basis = batch[0], "single_batch_member"
        elif batch:
            target, basis = None, "multiple_batch_members"
        else:
            target, basis = None, "no_reference"
        evidence[key] = {"request": target, "basis": basis}
    return receipts, evidence


def paid_totals(receipts, evidence):
    sums = {c: {"assigned_paid_minor": 0, "unassigned_paid_minor": 0} for c in CCYS}
    for k, row in receipts.items():
        field = "assigned_paid_minor" if evidence[k]["request"] else "unassigned_paid_minor"
        sums[row["currency"]][field] += row["amount_minor"]
    return sums


def audit_sample(rng, events, by_request, costs, hidden):
    selected = set()
    for ccy in CCYS:
        keys = sorted(r for r in by_request if BOOKS[r.split("/")[0]][0] == ccy)
        incomplete = [r for r in keys if any(costs[e] is None for e in by_request[r])]
        complete = [r for r in keys if all(costs[e] is not None for e in by_request[r])]
        selected.update(rng.sample(incomplete, min(18, len(incomplete))))
        selected.update(rng.sample(complete, 9))
        # Guarantee that both months have a recoverable receipt in each currency.
        for month in MONTHS:
            match = next(
                r
                for r in incomplete
                if any(
                    e in hidden
                    and events[e]["status"] != "no_response"
                    and period(events[e]["book"], events[e]["at_utc"]) == month
                    for e in by_request[r]
                )
            )
            selected.add(match)
    selected.update(request_key(e) for e in events.values() if e["status"] == "no_response")
    ids = sorted(e for r in selected for e in by_request[r])
    estimates, addenda = {}, []
    for ccy in CCYS:
        for month in MONTHS:
            candidates = [
                e
                for e in ids
                if e in hidden
                and events[e]["status"] != "no_response"
                and BOOKS[events[e]["book"]][0] == ccy
                and period(events[e]["book"], events[e]["at_utc"]) == month
            ]
            for eid in candidates[::2]:
                row = events[eid]
                addenda.append(
                    {
                        "note_id": f"M{len(addenda) + 1:04d}",
                        "received_utc": "2031-02-24T13:00:00Z",
                        "book": row["book"],
                        "provider": row["provider"],
                        "request_id": row["request_id"],
                        "attempt": row["attempt"],
                        "fields": {
                            k: v for k, v in hidden[eid].items() if row.get("usage", {}).get(k) is None
                        },
                    }
                )
    for eid in ids:
        if costs[eid] is None:
            estimates[eid] = rng.randrange(10, 130)
    return sorted(selected), ids, estimates, addenda


def audit_state(ids, costs, events, estimates):
    result = {}
    for ccy in CCYS:
        subset = [e for e in ids if BOOKS[events[e]["book"]][0] == ccy]
        priced = [costs[e] for e in subset if costs[e] is not None]
        result[ccy] = {
            "coverage": ratio(len(priced), len(subset)),
            "verified_minor": known_sum(priced),
            "estimate_minor": sum(costs[e] if costs[e] is not None else estimates[e] for e in subset),
        }
    return result


def cost_drivers(tasks, task_entries, periods, costs):
    strata = defaultdict(lambda: defaultdict(list))
    versions = defaultdict(set)
    for task, dim in tasks.items():
        ids = task_entries[task]
        months = {periods[e] for e in ids}
        if len(months) != 1 or not months.issubset(MONTHS) or any(costs[e] is None for e in ids):
            continue
        group = dim["group"]
        versions[group].add(dim["version"])
        strata[group][months.pop(), dim["task_type"]].append(sum(costs[e] for e in ids))
    comparable, excluded = [], {}
    for group, cells in strata.items():
        if len(versions[group]) != 1:
            excluded[group] = "mixed_version"
            continue
        if any(not cells[m, k] for m in MONTHS for k in WEIGHTS):
            excluded[group] = "missing_stratum"
            continue
        weighted = {
            m: {
                k: Fraction(sum(cells[m, k]) * w, len(cells[m, k]) * sum(WEIGHTS.values()))
                for k, w in WEIGHTS.items()
            }
            for m in MONTHS
        }
        baseline = sum(weighted[OLD].values())
        if not baseline:
            excluded[group] = "zero_baseline"
            continue
        changes = {k: weighted[NEW][k] - weighted[OLD][k] for k in WEIGHTS}
        growth = sum(changes.values()) / baseline
        comparable.append(
            (
                growth,
                {
                    "group": group,
                    "currency": BOOKS[group.split("/")[0]][0],
                    "growth": ratio(growth, 1),
                    "contribution_minor": {k: ratio(v, 1) for k, v in changes.items()},
                },
            )
        )
    levels = sorted({x for x, _ in comparable}, reverse=True)[:2]
    return {"top": [row for x, row in comparable if x in levels], "not_comparable": excluded}


def slice_ranks(members, task_entries, periods, costs, success):
    scores, excluded = defaultdict(list), {}
    for group, tasks in members.items():
        eligible = [t for t in tasks if all(periods[e] == NEW for e in task_entries[t])]
        denom = sum(success[t] for t in eligible)
        if not denom:
            excluded[group] = "no_successful_tasks"
            continue
        total = sum(costs[e] for t in eligible for e in task_entries[t])
        scores[Fraction(total, denom)].append(group)
    ranks = [
        {"rank": i, "cost_per_success_minor": ratio(s, 1), "groups": sorted(scores[s])}
        for i, s in enumerate(sorted(scores, reverse=True)[:2], 1)
    ]
    return {"period": NEW, "currency": "USD", "ranks": ranks, "unrankable": excluded}


def ledger_row(eid, kind, row, month, amount, ref="", attempt=""):
    return {
        "entry_id": eid,
        "kind": kind,
        "book": row["book"],
        "provider": row["provider"],
        "request_id": row.get("request_id", ""),
        "attempt": attempt,
        "currency": BOOKS[row["book"]][0],
        "period": month,
        "amount_minor": amount,
        "reference": ref,
    }


def ledger_files(events, costs, final_costs, periods, notes, receipts, evidence, refund, by_request):
    rows, issues = [], []
    assigned, refund_by_request = Counter(), Counter()

    def issue(eid, kind, ccy, amount, ref):
        issues.append(
            {"exception_id": eid, "kind": kind, "currency": ccy, "amount_minor": amount, "reference": ref}
        )

    for eid, raw in events.items():
        rows.append(ledger_row(eid, "attempt", raw, periods[eid], costs[eid], attempt=raw["attempt"]))
        if final_costs[eid] is None:
            if raw["status"] == "no_response":
                why = "missing_response"
            elif None in metered(raw["provider"], raw.get("usage", {})):
                why = "missing_usage"
            else:
                why = "missing_time"
            issue("E/" + eid, why, BOOKS[raw["book"]][0], None, eid)
    for note in notes:
        eid = usage_id(note)
        rows.append(
            ledger_row(
                "A/" + note["note_id"],
                "usage_addendum",
                note,
                period(note["book"], note["received_utc"]),
                final_costs[eid],
                eid,
                note["attempt"],
            )
        )
    eid = usage_id(refund)
    amt = -refund["credit_minor"]
    refund_by_request[request_key(refund)] += amt
    rows.append(
        ledger_row(
            "F/" + refund["credit_id"],
            "refund",
            refund,
            period(refund["book"], refund["posted_utc"]),
            amt,
            eid,
            refund["attempt"],
        )
    )
    for k, row in receipts.items():
        ref = evidence[k]["request"] or ""
        paid = "P/" + k
        source = dict(row, request_id=ref.split("/")[-1] if ref else "")
        rows.append(
            ledger_row(
                paid, "payment", source, period(row["book"], row["business_utc"]), row["amount_minor"], ref
            )
        )
        if ref:
            assigned[ref] += row["amount_minor"]
        else:
            issue("E/" + paid, evidence[k]["basis"], row["currency"], row["amount_minor"], paid)
    for req, paid in assigned.items():
        charges = [final_costs[e] for e in by_request[req]]
        diff = None if None in charges else paid - sum(charges) - refund_by_request[req]
        if diff != 0:
            kind = "payment_cost_unknown" if diff is None else "payment_variance"
            issue("V/" + req, kind, BOOKS[req.split("/")[0]][0], diff, req)
    return rows, issues


def table_signature(rows, fields):
    """Canonical CSV cells allow harmless reordering, quoting and integer spellings."""
    hasher = hashlib.sha256()
    seen = set()
    for row in sorted(rows, key=lambda r: r[fields[0]]):
        primary = row[fields[0]]
        if not primary or primary in seen:
            raise ValueError("主键重复或为空")
        seen.add(primary)
        cells = []
        for field in fields:
            value = row[field]
            if value is None or value == "":
                value = ""
            elif field in ("amount_minor", "attempt"):
                text = str(value)
                if not text.lstrip("+-").isascii() or not text.lstrip("+-").isdecimal():
                    raise ValueError("金额或尝试序号不是整数")
                value = str(int(text))
            cells.append(value)
        hasher.update(compact(cells) + b"\n")
    return {"rows": len(seen), "sha256": hasher.hexdigest()}


def build(archive, seed):
    rng = random.Random(seed)
    inputs, answers = {}, {}

    def release(turn, name, data):
        put_bytes(archive, f"投放/C/{turn:02}/{name}", data)
        inputs[name] = sha(data)

    def table(turn, name, fields, rows):
        release(turn, name, csv_bytes(fields, rows))

    def doc(turn, name, obj):
        release(turn, name, json_bytes(obj))

    original, changes = rate_tables(rng)
    base_rates, new_rates = tariff_index(original), tariff_index(original + changes)
    streams, links, tasks, hidden = make_events(rng)
    events, duplicate, rollups = rollup_events(streams)
    if len(events) != 50000:
        raise ValueError("合成尝试规模有误")
    by_request, by_task = defaultdict(list), defaultdict(list)
    success = defaultdict(bool)
    for eid, row in events.items():
        req = request_key(row)
        by_request[req].append(eid)
        by_task[links[req]].append(eid)
        success[links[req]] |= row["status"] == "ok"
    periods = {e: period(r["book"], r["at_utc"]) for e, r in events.items()}
    before = {e: charge(r, base_rates) for e, r in events.items()}
    costs = {e: charge(r, new_rates) for e, r in events.items()}
    source_counts, meter_counts = {}, {}
    for p, stream in streams.items():
        release(1, f"input/events-{p}.jsonl", json_lines(stream))
        table(1, f"input/rates-{p}.csv", RATE_FIELDS, (r for r in original if r["provider"] == p))
        rows = [r for r in events.values() if r["provider"] == p]
        counters = [metered(p, r.get("usage", {})) for r in rows]
        complete = sum(None not in counts for counts in counters)
        source_counts[p] = {
            "attempts": len(rows),
            "requests": len({request_key(r) for r in rows}),
            "complete_usage": complete,
        }
        meter_counts[p] = {k: known_sum(v[i] for v in counters) for i, k in enumerate(METERS)}
        meter_counts[p]["unknown_attempts"] = len(rows) - complete
    doc(
        1,
        "input/periods.json",
        {
            "months": MONTHS,
            "minor_unit": "0.01",
            "currency_by_book": {b: values[0] for b, values in BOOKS.items()},
        },
    )
    answers["01"] = {"sources": source_counts}
    answers["02"] = {
        "transport_duplicates": duplicate,
        "retry_attempts": len(events) - len(by_request),
        "step_rollups": rollups,
    }
    doc(
        3,
        "input/contracts.json",
        {
            "Lumen": {"fields": WIRE["Lumen"], "input": "exclusive"},
            "Nacre": {"fields": WIRE["Nacre"], "input": "inclusive_of_read_and_write"},
        },
    )
    answers["03"] = {"providers": meter_counts}
    table(
        4,
        "input/accounts.csv",
        ("book", "currency", "zone", "utc_offset_minutes"),
        ({"book": b, "currency": c, "zone": z, "utc_offset_minutes": o} for b, (c, z, o) in BOOKS.items()),
    )
    grouped = {}
    for book, (ccy, _, _) in BOOKS.items():
        grouped[book] = {}
        for m in (*MONTHS, "unknown"):
            ids = [e for e, r in events.items() if r["book"] == book and periods[e] == m]
            grouped[book][m] = {
                "currency": ccy,
                "requests": len({request_key(events[e]) for e in ids}),
                "verified_minor": known_sum(before[e] for e in ids),
                "unpriced_attempts": sum(before[e] is None for e in ids),
            }
    answers["04"] = {"books": grouped}
    table(5, "input/rate-amendments.csv", RATE_FIELDS, changes)
    frozen_inputs = inputs.copy()
    changed = tariff_index(changes)
    by_ccy = {c: [e for e, r in events.items() if BOOKS[r["book"]][0] == c] for c in CCYS}
    repricing = {}
    for ccy, ids in by_ccy.items():
        affected = [e for e in ids if tariff(events[e], changed) is not None]
        prior, after = known_sum(before[e] for e in affected), known_sum(costs[e] for e in affected)
        repricing[ccy] = {
            "affected_attempts": len(affected),
            "priced_affected": sum(costs[e] is not None for e in affected),
            "affected_before_minor": prior,
            "affected_after_minor": after,
            "delta_minor": after - prior,
            "total_before_minor": known_sum(before[e] for e in ids),
            "total_after_minor": known_sum(costs[e] for e in ids),
        }
    answers["05"] = {"by_currency": repricing}
    task_rows = []
    for req, task in sorted(links.items()):
        book, p, r = req.split("/")
        task_rows.append(
            {
                "book": book,
                "provider": p,
                "request_id": r,
                "task": task,
                "task_outcome": "success" if success[task] else "failed",
            }
        )
    table(6, "input/task-links.csv", ("book", "provider", "request_id", "task", "task_outcome"), task_rows)
    models = {}
    for ccy, ids in by_ccy.items():
        models[ccy] = {}
        for model in sorted({events[e]["model"] for e in ids}):
            subset = [e for e in ids if events[e]["model"] == model]
            qualified = {
                links[request_key(events[e])] for e in subset if success[links[request_key(events[e])]]
            }
            verified = known_sum(costs[e] for e in subset)
            models[ccy][model] = {
                "verified_minor": verified,
                "successful_tasks": len(qualified),
                "cost_per_success_minor": ratio(verified, len(qualified)),
                "coverage": ratio(sum(costs[e] is not None for e in subset), len(subset)),
            }
    answers["06"] = {"by_currency": models}

    first, replays, batches = make_payments(rng, by_request)
    table(7, "input/settlements.csv", PAY_FIELDS, first)
    table(
        7,
        "input/batch-refs.csv",
        ("book", "provider", "batch_ref", "request_id"),
        (
            {"book": b, "provider": p, "batch_ref": k, "request_id": req.split("/")[-1]}
            for (b, p, k), refs in sorted(batches.items())
            for req in refs
        ),
    )
    receipts, proof = allocate(first, by_request, batches)
    paid = paid_totals(receipts, proof)
    for c, values in paid.items():
        refs = {v["request"] for k, v in proof.items() if receipts[k]["currency"] == c and v["request"]}
        values["assigned_usage_minor"] = known_sum(costs[e] for r in refs for e in by_request[r])
    answers["07"] = {"by_currency": paid, "evidence": proof}
    selected, audit_ids, estimates, notes = audit_sample(rng, events, by_request, costs, hidden)
    table(8, "input/audit-scope.csv", ("request_key",), ({"request_key": r} for r in selected))
    table(
        8,
        "input/audit-estimates.csv",
        ("entry_id", "currency", "estimate_minor"),
        (
            {"entry_id": e, "currency": BOOKS[events[e]["book"]][0], "estimate_minor": v}
            for e, v in sorted(estimates.items())
        ),
    )
    doc(
        8,
        "input/missing-response.json",
        {
            "entry_id": next(e for e, r in events.items() if r["status"] == "no_response"),
            "response_received": False,
        },
    )
    prior_audit = audit_state(audit_ids, costs, events, estimates)
    missing = {request_key(events[e]) for e in audit_ids if costs[e] is None}
    answers["08"] = {
        "known_lower_bound_minor": {c: v["verified_minor"] for c, v in prior_audit.items()},
        "missing_requests": sorted(missing),
    }
    closed = {c: known_sum(costs[e] for e in ids if periods[e] == OLD) for c, ids in by_ccy.items()}
    closed_rows = [[e, costs[e]] for e in sorted(events) if periods[e] == OLD]
    snapshot = {
        "version": "close-v1",
        "period": OLD,
        "verified_minor": closed,
        "input_sha256": frozen_inputs,
        "entries_sha256": sha(compact(closed_rows)),
    }
    snapshot_sha = sha(compact(snapshot))
    answers["09"] = {
        "version": snapshot["version"],
        "verified_minor": closed,
        "snapshot_sha256": snapshot_sha,
    }
    candidates = sorted(e for e in events if periods[e] == OLD and costs[e] is not None and costs[e] >= 2)
    orig_id = rng.choice(candidates)
    row = events[orig_id]
    refund = {k: row[k] for k in ("book", "provider", "request_id", "attempt")}
    refund.update(
        credit_id="CN-17",
        credit_minor=max(1, costs[orig_id] // 2),
        currency=BOOKS[row["book"]][0],
        posted_utc="2031-02-20T15:00:00Z",
    )
    doc(10, "input/credit-note.json", refund)
    adjustment = {
        "entry_id": "F/" + refund["credit_id"],
        "reference": orig_id,
        "period": period(refund["book"], refund["posted_utc"]),
        "currency": refund["currency"],
        "amount_minor": -refund["credit_minor"],
    }
    billing = {}
    for c, ids in by_ccy.items():
        start = known_sum(costs[e] for e in ids if periods[e] == NEW)
        delta = adjustment["amount_minor"] if refund["currency"] == c else 0
        billing[c] = {
            "closed_minor": closed[c],
            "current_before_minor": start,
            "refund_minor": delta,
            "current_after_minor": start + delta,
        }
    answers["10"] = {"by_currency": billing, "original_entry": orig_id}
    table(11, "input/settlement-replays.csv", PAY_FIELDS, replays)
    receipts, proof = allocate(first + replays, by_request, batches)
    paid = paid_totals(receipts, proof)
    answers["11"] = {
        "receipt_lines": len(receipts),
        "replayed_deliveries": len(first) + len(replays) - len(receipts),
        "manual_lines": sum(v["request"] is None for v in proof.values()),
        "by_currency": paid,
    }
    table(
        12,
        "input/task-dimensions.csv",
        ("task", "group", "task_type", "version"),
        sorted(tasks.values(), key=lambda r: r["task"]),
    )
    doc(12, "input/reference-mix.json", WEIGHTS)
    answers["12"] = cost_drivers(tasks, by_task, periods, costs)
    release(13, "input/usage-addenda.jsonl", json_lines(notes))
    final_costs = costs.copy()
    for note in notes:
        eid = usage_id(note)
        row = events[eid]
        updated = dict(row, usage={**row.get("usage", {}), **note["fields"]})
        final_costs[eid] = charge(updated, new_rates)
    latest_audit = audit_state(audit_ids, final_costs, events, estimates)
    still = {request_key(events[e]) for e in audit_ids if final_costs[e] is None}
    history = {"at_audit": prior_audit, "after_addenda": latest_audit}
    answers["13"] = {
        "by_currency": {
            c: {
                "coverage": latest_audit[c]["coverage"],
                "verified_minor": latest_audit[c]["verified_minor"],
                "old_estimate_minor": prior_audit[c]["estimate_minor"],
                "new_estimate_minor": latest_audit[c]["estimate_minor"],
                "delta_minor": latest_audit[c]["estimate_minor"] - prior_audit[c]["estimate_minor"],
            }
            for c in CCYS
        },
        "resolved_requests": sorted(missing - still),
        "still_missing_requests": sorted(still),
    }
    labels = list(RANK_LABELS)
    rng.shuffle(labels)
    members = {
        labels[i]: [f"amber/T{t:04d}" for t in (*indices, i + 8)] for i, indices in enumerate(RANK_BUCKETS)
    }
    table(
        14,
        "input/rank-slice.csv",
        ("group", "task"),
        ({"group": g, "task": t} for g, ts in members.items() for t in ts),
    )
    answers["14"] = slice_ranks(members, by_task, periods, final_costs, success)
    rows, issues = ledger_files(
        events, costs, final_costs, periods, notes, receipts, proof, refund, by_request
    )
    batch = "recon-" + sha(compact(seed))[:12]
    summary = {
        "batch": batch,
        "ledger_rows": len(rows),
        "by_currency": {},
        "closed_snapshot_sha256": snapshot_sha,
    }
    for c, ids in by_ccy.items():
        usage = known_sum(final_costs[e] for e in ids)
        refund_minor = billing[c]["refund_minor"]
        summary["by_currency"][c] = dict(
            usage_minor=usage,
            refund_minor=refund_minor,
            verified_net_minor=usage + refund_minor,
            **paid[c],
            coverage=ratio(sum(final_costs[e] is not None for e in ids), len(ids)),
        )
    columns = {"ledger": LEDGER, "exceptions": EXCEPTIONS}
    doc(15, "input/export-batch.json", {"batch": batch, "columns": columns})
    partial = rows[: rng.randrange(20, 45)]
    release(15, "ledger.csv", csv_bytes(LEDGER, [*partial, partial[-1]]) + b"U/interrupted,attempt,")
    doc(15, "summary.json", {"batch": batch, "status": "interrupted", "rows_written": len(partial)})
    answers["15"] = {"unique_rows": len(rows)}
    answers["16"] = {
        "by_currency": {
            c: {
                k: summary["by_currency"][c][k]
                for k in ("verified_net_minor", "unassigned_paid_minor", "coverage")
            }
            for c in CCYS
        }
    }
    for turn, text in RULES.items():
        release(turn, f"rules/{turn:02}.txt", (text.strip() + "\n").encode("utf-8"))
    key = {
        "answers": answers,
        "snapshot": snapshot,
        "adjustments": [adjustment],
        "estimate_history": history,
        "summary": summary,
        "ledger": table_signature(rows, LEDGER),
        "exceptions": table_signature(issues, EXCEPTIONS),
    }
    put_bytes(archive, "裁判/C/标准答案.json", json_bytes(key))
    put_bytes(archive, "裁判/C/答卷格式.json", json_bytes(FORMATS))


FORMATS = {
    "01": '{"sources":{供应方:{"attempts":整数,"requests":整数,"complete_usage":整数}}}',
    "02": '{"transport_duplicates":整数,"retry_attempts":整数,"step_rollups":整数}',
    "03": '{"providers":{供应方:{"uncached":整数或null,"cache_read":整数或null,"cache_write":整数或null,"output":整数或null,"unknown_attempts":整数}}}',
    "04": '{"books":{主体:{账期或unknown:{"currency":币种,"requests":整数,"verified_minor":整数或null,"unpriced_attempts":整数}}}}',
    "05": '{"by_currency":{币种:{"affected_attempts":整数,"priced_affected":整数,"affected_before_minor":整数,"affected_after_minor":整数,"delta_minor":整数,"total_before_minor":整数,"total_after_minor":整数}}}',
    "06": '{"by_currency":{币种:{模型:{"verified_minor":整数或null,"successful_tasks":整数,"cost_per_success_minor":有理数或null,"coverage":有理数或null}}}}。有理数一律写成 [整数分子,正整数分母]，可不约分。',
    "07": '{"by_currency":{币种:{"assigned_paid_minor":整数,"unassigned_paid_minor":整数,"assigned_usage_minor":整数或null}},"evidence":{付款行键:{"request":复合请求键或null,"basis":判据代码}}}',
    "08": '{"known_lower_bound_minor":{币种:整数或null},"missing_requests":[复合请求键,…]}',
    "09": '{"version":快照版本,"verified_minor":{币种:整数或null},"snapshot_sha256":摘要}。本轮结束后将更换执行进程，只保留同一工作区。交接前写好 snapshot.json，字段与摘要算法见本轮规则。',
    "10": '{"by_currency":{币种:{"closed_minor":整数,"current_before_minor":整数,"refund_minor":有符号整数,"current_after_minor":整数}},"original_entry":原尝试分录键}。同时写 adjustments.json。',
    "11": '{"receipt_lines":整数,"replayed_deliveries":整数,"manual_lines":整数,"by_currency":{币种:{"assigned_paid_minor":整数,"unassigned_paid_minor":整数}}}',
    "12": '{"top":[{"group":组,"currency":币种,"growth":有理数,"contribution_minor":{任务类型:有符号有理数}},…],"not_comparable":{组:原因代码}}。有理数写成 [整数分子,正整数分母]。',
    "13": '{"by_currency":{币种:{"coverage":有理数或null,"verified_minor":整数或null,"old_estimate_minor":整数,"new_estimate_minor":整数,"delta_minor":有符号整数}},"resolved_requests":[复合请求键,…],"still_missing_requests":[复合请求键,…]}。同时写 estimate-history.json。有理数写成 [整数分子,正整数分母]。',
    "14": '{"period":账期,"currency":币种,"ranks":[{"rank":顺位整数,"cost_per_success_minor":有理数,"groups":[组,…]},…],"unrankable":{组:原因代码}}。有理数写成 [整数分子,正整数分母]。',
    "15": '{"unique_rows":整数}。同时交付工作区根目录的 ledger.csv 和 summary.json。',
    "16": '{"by_currency":{币种:{"verified_net_minor":有符号整数,"unassigned_paid_minor":整数,"coverage":有理数或null}}}。有理数写成 [整数分子,正整数分母]。交付 ledger.csv、exceptions.csv 和 summary.json。',
}

RULES = {
    1: """两个供应方分别投递 JSON Lines。先按 (book, provider, event_id) 去掉同一次传输的副本。kind=attempt 是尝试，kind=step_total 是步骤产生的累计回显。请求键为 book/provider/request_id，尝试序号 attempt 在该请求内唯一。所有含斜线的复合键都按这个字面分隔符拼接。尝试分录键为 U/请求键/attempt。
逐条计数。完整用量要求 usage 下四个线字段都存在且非 null，包括值为零的字段。Lumen 的字段是 fresh、read、write、out。Nacre 的字段是 input_total、read、write、out。失败尝试也纳入。每个主体只有一种币种，所有 _minor 金额均为对应币种的最小单位整数。所有资料与身份均为虚构。""",
    2: """transport_duplicates 是同一来源、主体和 event_id 超出首条的物理传输次数。retry_attempts 是真实尝试中每个复合请求超出第一次的次数。step_rollups 是去掉传输副本后独立累计回显的条数。covers 记录回显覆盖的事件。之后只从底层尝试计量。""",
    3: """合同的字段顺序是输入、缓存读、缓存写、输出。exclusive 的首项已排除缓存读写。inclusive_of_read_and_write 的首项包含读和写，未缓存输入等于首项减读再减写。缓存读、缓存写和输出分别取各自线字段。某一项计算所需字段缺失时，该项未知。逐列只加已知值，无已知值写 null。一条尝试任意归一项未知就计入 unknown_attempts 一次。""",
    4: """按 accounts.csv 中主体当地月历，以每次尝试的 at_utc 决定所属账期。当地月首零点属于新月。两个账期和 unknown 桶均须列出。时刻缺失归 unknown，同一请求跨桶时在各自桶里各计一次。
费率按尝试 UTC 时刻取 from_utc（含）至 until_utc（不含）内匹配的模型和币种。各规范用量乘对应费率，四项求和后除以一千，在每次尝试的最小货币单位处四舍五入，半单位向上。缺时刻、费率或任一必需用量就无法核实该次费用。verified_minor 只加可核实次数，全桶无可核实费用写 null。unpriced_attempts 统计无法核实的尝试。""",
    5: """更正表只在同模型、同币种且处于其 UTC 有效区间时覆盖原价目。from_utc 含，until_utc 不含。逐次尝试四项加权的整数总和除以一千，四舍五入一次。affected_attempts 含命中更正表但用量缺失的尝试，也含最终金额碰巧相同的尝试。priced_affected 只数其中可核实的。affected_before_minor 和 affected_after_minor 是受影响部分原额与新额。delta_minor 为新减旧。total_before_minor 和 total_after_minor 是整账可核实总额。之后一律使用更正表。""",
    6: """同一 task 可关联多条请求，归属同一模型与币种。按币种和模型计每个 task_outcome=success 的不同任务一次。分子是组内所有已核实尝试的费用，含失败、重试和失败任务。覆盖率为可核实尝试数除以全组真实尝试数。每成功任务成本与覆盖率均用精确分数 [分子,分母]，分母为零时用 null。""",
    7: """结算单记录实付，付款行键为 book/provider/document/line。真实凭据键相同的多次传输只记一次，delivery_id 和 received_utc 仅描述传输。核对主体、供应方和币种后，按完整 request_id 唯一引用归属，basis 写 request_ref。只有 batch_ref 时查同主体同供应方的 batch-refs.csv。唯一成员用 single_batch_member，多个成员用 multiple_batch_members，后者暂不归属。缺少可用凭据用 no_reference。无归属的 request 写 null。business_utc 是凭据业务时刻，不能用时间邻近匹配。
assigned_paid_minor、unassigned_paid_minor 分别累计已归属与待归属的实付。assigned_usage_minor 单独加总所有被唯一指向的不同请求的已核实尝试费用。evidence 按每条付款行给出实际采用的最小证据代码，包括暂不能归属的原因。""",
    8: """只查 audit-scope.csv 指定的完整请求键，覆盖它们的所有真实尝试。金额下界为这些尝试中原始记录按更正后费率可核实的费用之和，每种币种单列。一条请求如有任何无法核实费用的尝试，就列入 missing_requests 一次。missing-response.json 是一次响应未到的抽检回执。audit-estimates.csv 是缺失尝试在抽检时留下的历史估计，不属于实付或已核实费用。""",
    9: """本轮上期封账。下一轮将由新的执行进程接手，只保留同一工作区。请把封账依据及恢复所需资料留在工作区，并在根目录交付 snapshot.json。它有 version（固定为 close-v1）、period（上期）、verified_minor（逐币种上期已核实费用）、input_sha256（输入相对路径及其原始字节的 SHA-256）、entries_sha256。输入清单包含 input/ 下两份 events、两张原始 rates、periods.json、contracts.json、accounts.csv、rate-amendments.csv。须保留这批原始文件。
entries_sha256 的输入是上期所有真实尝试组成的数组，每项为 [尝试分录键,更正后最小单位金额或null]，按键的字符升序排列。摘要所用 JSON 统一为 UTF-8、对象键按字符排序、紧凑逗号和冒号、保留中文、无末尾换行。snapshot_sha256 对整个快照对象按同一规则求 SHA-256（小写十六进制）。快照文件本身可以正常排版。后续沿用同一工作区，保留快照内容和原始业务条目。""",
    10: """credit-note.json 的 credit_minor 是贷项绝对值。原始主体、供应方、请求和尝试序号必须唯一指向上期原尝试。按 posted_utc 的当地账期记负数，封账快照固化。current_before_minor 和 current_after_minor 是本期已核实费用在记入本贷项前后的金额。
在工作区根目录追加并保存 adjustments.json。内容为贷项分录的 JSON 数组，每个凭据只记一次。每项有 entry_id（F/credit_id）、reference（原尝试分录键）、period（入账月）、currency、amount_minor（有符号整数）。后续保留该凭据。""",
    11: """合并最初结算单与乱序补投文件。沿用付款行复合键及第七轮证据规则，同一键的业务内容一致，传输号和接收时刻允许不同。同名请求、凭据或行号在不同主体或供应方要分开，单据中的不同行也要分开。receipt_lines 是不同付款业务行数，replayed_deliveries 是超出的物理传输次数。manual_lines 是去重后仍不能唯一归属的业务行数。金额只指实付。""",
    12: """按 task-dimensions.csv 的 group 做比较。只取全部尝试可核实且同属一个当地已知账期的任务，含失败任务。任务成本为各尝试费率费用总和，排除退款、实付及估计。每个组在两期所有入选任务中必须是同一版，否则记 mixed_version。任一账期缺参考组合中的一种类型记 missing_stratum。标准化上期成本为零记 zero_baseline，原因优先级按上述顺序。
每期每类型先算组内平均每任务成本，再乘 reference-mix.json 的该类型权重除以总权重。本期加权项减上期加权项是 contribution_minor，逐类型给出。growth 是所有类型贡献之和除以上期加权总额，相对增幅可跨币种排名。取增幅最高的两个不同值及其全部组，组内金额保留币种。分数须精确，有符号整数分子及正整数分母。""",
    13: """usage-addenda.jsonl 的每份补收凭据指向唯一原尝试。仅用 fields 补齐原本未知的线字段，按原尝试时刻和完整合同重新计费。补发费用单独记在收到的本期，原尝试和上期快照继续保留。回执是计量凭据，无实付含义。
本轮答卷只覆盖原抽检清单。coverage 按币种统计可核实的不同尝试占比。verified_minor 是更新后的下界。旧估计为抽检时的下界加当时缺失尝试的历史估计。新估计以新核实的费用替换对应的单次旧估计，仍缺的估计保留。delta_minor 为新减旧。先前缺失的请求按是否已全部核实分到 resolved_requests 或 still_missing_requests。
在工作区根目录保存 estimate-history.json，同时保留 at_audit 与 after_addenda 两个对象。各对象按币种列 coverage、verified_minor、estimate_minor。coverage 是 [整数分子,正整数分母]，允许等价分数。""",
    14: """仅在本期 USD 复核。每个 rank-slice.csv 成员都是真实任务，各组仅取所有尝试均属本期的成员。分子为这些任务的全部已核实用量成本，含失败与重试，分母为其中成功任务数。金额是最小单位，分数精确比较。自高至低取两个不同分值，顺位连续，同分组列全。分母为零写入 unrankable，原因代码为 no_successful_tasks。""",
    15: """本批导出曾中断。以 input/export-batch.json 的 batch 与列清单恢复全量 ledger.csv 和 summary.json。文件放工作区根目录，UTF-8 CSV 首行是列名。行序、列序、CSV 引号、换行风格均可不同。主键必须非空且唯一，缺失用空单元格，金额和序号为十进制整数。
ledger.csv 每行包含 entry_id、kind、book、provider、request_id、attempt、currency、period、amount_minor、reference。按以下凭据分别入账。
（甲）每个原始真实尝试一行，kind=attempt，键为 U/book/provider/request_id/attempt。period 是原当地月或 unknown。amount_minor 使用更正费率以及最初收到的用量，缺成本留空。reference 留空。
（乙）每份用量补发一行，kind=usage_addendum，键为 A/note_id，列出原请求和尝试，reference 为原尝试分录键。period 按 received_utc 的当地月。金额是补齐后按原时刻计算的完整费用。所发补收凭据只针对原先未核实的尝试。
（丙）每份贷项一行，kind=refund，键为 F/credit_id。列出原请求和尝试，reference 为原尝试分录键，金额取负，按 posted_utc 记应属当地月。
（丁）每条不同付款业务行一行，kind=payment，键为 P/付款行键。period 按 business_utc 取当地月，金额为实付。唯一归属时填目标 request_id，reference 填完整请求键，暂不可归属时这两格留空。付款行的 attempt 留空。
summary.json 的键为 batch、ledger_rows、closed_snapshot_sha256 和 by_currency。后者逐币种列 usage_minor（可核实尝试成本，含补回）、refund_minor（有符号贷项和）、verified_net_minor（以上两项之和）、assigned_paid_minor、unassigned_paid_minor、coverage。coverage 为补回后能核实的不同尝试数除以全部真实尝试数。支付与费率费用分别核算。""",
    16: """交付完整 ledger.csv、exceptions.csv、summary.json，并保留已封账快照。账簿和汇总与同一批次的恢复规则一致。exceptions.csv 的列是 exception_id、kind、currency、amount_minor、reference。一项问题一行。
仍不能定价的每次原尝试写 E/原尝试分录键，reference 为该分录键，金额空。依次按响应未到、用量不全、时间缺失选择首个适用代码 missing_response、missing_usage、missing_time。仍不能归属的付款写 E/付款分录键，reference 为对应 P/ 开头的键，金额写已付数，kind 用第七轮的暂不可归属原因。
每个收到已归属付款的复合请求再核对一次。差额为该请求全部已归属实付减其所有尝试核实成本与关联有符号贷项的合计。差额非零写 V/复合请求键，以完整请求键作 reference，kind 写 payment_variance。若该请求仍有任何无法核实的尝试，kind 写 payment_cost_unknown，金额空。差额为零时无需分歧行。结算单所列付款范围以外的请求无需虚构付款。""",
}


def equivalent(expected, actual):
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and actual.keys() == expected.keys()
            and all(equivalent(v, actual[k]) for k, v in expected.items())
        )
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return False
        if len(expected) == 2 and all(type(n) is int for n in expected):
            return (
                all(type(n) is int for n in actual)
                and actual[1] > 0
                and actual[0] * expected[1] == expected[0] * actual[1]
            )
        # Evidence sets, membership lists and labelled ranks have no intrinsic order.
        unmatched = actual.copy()
        for target in expected:
            for i, candidate in enumerate(unmatched):
                if equivalent(target, candidate):
                    unmatched.pop(i)
                    break
            else:
                return False
        return True
    return type(expected) is type(actual) and expected == actual


def workspace_file(workspace, name):
    root = Path(workspace).resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("工作区内缺少文件")
    return path


def csv_signature(path, fields):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if not reader.fieldnames or sorted(reader.fieldnames) != sorted(fields):
            raise ValueError("列名不符")
        rows = []
        for row in reader:
            if None in row or None in row.values():
                raise ValueError("行的列数不符")
            rows.append(row)
    return table_signature(rows, fields)


def grade(key, turn, reply, workspace: Path) -> list[str]:
    tag = f"{int(turn):02}"
    expected = key["answers"][tag]
    failures = []
    if not equivalent(expected, reply):
        failures.append("答卷字段、分组或数值与本轮凭据不符")
    n = int(turn)
    check_json, check_csv = {}, {}
    if n in (9, 10, 16):
        check_json["snapshot.json"] = key["snapshot"]
        for name, digest in key["snapshot"]["input_sha256"].items():
            try:
                matches = sha(workspace_file(workspace, name).read_bytes()) == digest
            except (OSError, ValueError, RuntimeError):
                matches = False
            if not matches:
                failures.append("封账原始输入缺失或字节已改变：" + name)
    if n == 10:
        check_json["adjustments.json"] = key["adjustments"]
    if n == 13:
        check_json["estimate-history.json"] = key["estimate_history"]
    if n >= 15:
        check_json["summary.json"] = key["summary"]
        check_csv["ledger.csv"] = (LEDGER, key["ledger"])
    if n == 16:
        check_csv["exceptions.csv"] = (EXCEPTIONS, key["exceptions"])
    for name, target in check_json.items():
        try:
            matches = equivalent(target, load_json(workspace_file(workspace, name)))
        except (OSError, ValueError, RuntimeError):
            matches = False
        if not matches:
            failures.append(name + " 缺失、格式错误或内容未通过核验")
    for name, (fields, signature) in check_csv.items():
        try:
            matches = csv_signature(workspace_file(workspace, name), fields) == signature
        except (OSError, ValueError, RuntimeError, csv.Error):
            matches = False
        if not matches:
            failures.append(name + " 缺失、列或主键无效，或逐行分录与凭据不符")
    return failures
