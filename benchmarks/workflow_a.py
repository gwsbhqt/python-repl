"""四机发布复盘的合成数据与独立 SQL 答案。"""

import csv
import hashlib
import io
import math
import random
import sqlite3

from bench_io import json_bytes, load_json, put_bytes, same_json

COLUMNS = "event_id rev op machine local_s service request_id attempt status latency_ms".split()
SERVICES = "atlas birch cedar delta ember fjord grove hazel".split()
CLOCKS = {"m1": 17, "m2": -43, "m3": 88, "m4": 0}


def csv_bytes(rows, cols=COLUMNS):
    s = io.StringIO(newline="")
    w = csv.writer(s, lineterminator="\n")
    w.writerow(cols)
    w.writerows(rows)
    return s.getvalue().encode()


def build(z, seed):
    rng = random.Random(seed)
    cut = {s: 86400 + j * 430 for j, s in enumerate(SERVICES)}
    db = sqlite3.connect(":memory:")
    db.executescript(
        "CREATE TABLE e(phase INTEGER,event_id INTEGER,rev INTEGER,op TEXT,machine TEXT,local_s INTEGER,service TEXT,request_id INTEGER,attempt INTEGER,status INTEGER,latency_ms INTEGER); CREATE TABLE clock(machine TEXT PRIMARY KEY, offset_s INTEGER); CREATE TABLE rel(service TEXT PRIMARY KEY, cut_s INTEGER);"
    )
    db.executemany("INSERT INTO clock VALUES (?,?)", CLOCKS.items())
    db.executemany("INSERT INTO rel VALUES (?,?)", cut.items())
    manifest = {}

    def deliver(turn, path, blob, phase=None):
        name = f"投放/A/{turn:02}/{path}"
        put_bytes(z, name, blob)
        manifest[name] = {
            "bytes": len(blob),
            "sha256": hashlib.sha256(blob).hexdigest(),
        }
        if phase is not None:
            reader = csv.reader(io.StringIO(blob.decode()))
            assert next(reader) == COLUMNS
            db.executemany(
                "INSERT INTO e VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ((phase, *v) for v in reader),
            )

    def fact(i, utc):
        req = i - int(i % 8 == 1)
        s = SERVICES[(req // 7 + seed) % len(SERVICES)]
        h = tuple(CLOCKS)[(req * 3 + seed) % 4]
        threshold = 38 + (
            118 if s in SERVICES[:3] and cut[s] <= utc < cut[s] + 7200 else 0
        )
        code = 503 if rng.randrange(1000) < threshold else 200
        return (
            i,
            1,
            "upsert",
            h,
            utc + CLOCKS[h],
            s,
            req,
            1 + int(i % 8 == 1),
            code,
            rng.randrange(8, 2501),
        )

    shards = [[] for _ in range(48)]
    original = []
    for i in range(120000):
        hour, slot = divmod(i, 2500)
        row = fact(i, hour * 3600 + slot * 3600 // 2500)
        shards[hour].append(row)
        original.append(row)
        if (i + seed) % 121 == 0:
            shards[(hour + 1) % 48].append(row)
    for hour, rows in enumerate(shards):
        deliver(1, f"logs/h{hour:02}.csv", csv_bytes(rows), 0)
    deliver(1, "clock.csv", csv_bytes(CLOCKS.items(), ["machine", "offset_s"]))
    deliver(
        1,
        "字段约定.txt",
        (
            "所有输入都是虚构记录。UTC 相对秒 = local_s − offset_s。事件编号唯一；同一编号保留最高 rev；同一编号同一修订的重复投递只算一次。op=withdraw 时此编号不再有效。status 在 [500,600) 为错误。attempt 是请求内尝试序号。P95 为升序第 ceil(0.95*n) 项；时间范围一律左闭右开。并列全部列出，服务名按字母升序。\n"
        ).encode(),
    )
    deliver(4, "releases.csv", csv_bytes(cut.items(), ["service", "cut_s"]))
    fixes = []
    for ix in rng.sample(range(120000), 400):
        v = list(original[ix])
        v[1] = 2
        v[8] = 200 if v[8] >= 500 else 503
        fixes.append(tuple(v))
    delayed = [fact(i, rng.randrange(172800)) for i in range(120000, 121200)]
    batch = delayed + fixes + rng.sample(original, 300)
    rng.shuffle(batch)
    delta = csv_bytes(batch)
    deliver(5, "delta/batch.csv", delta, 1)
    deliver(7, "replays/second_delivery.csv", delta, 1)
    removed = rng.sample(original, 40)
    withdraw = [(v[0], 3, "withdraw", *v[3:]) for v in removed]
    deliver(11, "delta/withdrawals.csv", csv_bytes(withdraw + removed), 2)
    extension = [
        fact(i, rng.randrange(172800)) for i in range(121200, 121900)
    ] + rng.sample(delayed, 80)
    chunk = csv_bytes(extension)
    info = {
        "file": "arrival/pending.csv",
        "bytes": len(chunk),
        "sha256": hashlib.sha256(chunk).hexdigest(),
    }
    deliver(12, "arrival/receipt.json", json_bytes(info))
    deliver(12, info["file"], chunk[: len(chunk) // 2])
    deliver(13, info["file"], chunk, 3)

    def q(stmt, args=()):
        return db.execute(stmt, args).fetchall()

    def one(stmt, args=()):
        return q(stmt, args)[0][0]

    for v in range(4):
        db.execute(
            f"CREATE TABLE s{v} AS SELECT a.*, local_s-offset_s AS utc FROM (SELECT e.*, row_number() OVER(PARTITION BY event_id ORDER BY rev DESC) AS rk FROM e WHERE phase<=?) a JOIN clock USING(machine) WHERE rk=1 AND op<>'withdraw'",
            (v,),
        )
        db.execute(f"CREATE UNIQUE INDEX ix_s{v} ON s{v}(event_id)")

    def totals(v):
        n, err = q(f"SELECT COUNT(*), SUM(status BETWEEN 500 AND 599) FROM s{v}")[0]
        return {"events": n, "errors": err}

    def window(v):
        clause = f" FROM s{v} WHERE utc>=72000 AND utc<90000"
        failures = q(
            "SELECT count(*), count(DISTINCT request_id)"
            + clause
            + " AND status BETWEEN 500 AND 599"
        )[0]
        rank = math.ceil(0.95 * one("SELECT count(*)" + clause)) - 1
        return {
            "errors": failures[0],
            "failed_requests": failures[1],
            "p95_ms": one(
                "SELECT latency_ms" + clause + " ORDER BY latency_ms LIMIT 1 OFFSET ?",
                (rank,),
            ),
        }

    def release_counts(v, exempt=None):
        args = ()
        extra = ""
        if exempt:
            extra = " AND NOT(s.service=? AND utc>=? AND utc<?)"
            args = tuple(exempt)
        return q(
            f"SELECT s.service, count(*), sum(status BETWEEN 500 AND 599) FROM s{v} s JOIN rel USING(service) WHERE utc>=cut_s AND utc<cut_s+7200"
            + extra
            + " GROUP BY s.service ORDER BY s.service",
            args,
        )

    def ranks(rows, n):
        high = sorted({d for s, d in rows}, reverse=True)[:n]
        return [
            {"count": d, "services": sorted(s for s, k in rows if k == d)} for d in high
        ]

    ans = {}
    r0, r1, r2, r3 = map(totals, range(4))
    ans[1] = {"raw_rows": one("SELECT count(*) FROM e WHERE phase=0"), **r0}
    ans[2] = {
        "retried_requests": one(
            "SELECT count(*) FROM (SELECT request_id FROM s0 GROUP BY request_id HAVING count(DISTINCT attempt)>1)"
        ),
        "final_failed_requests": one(
            "SELECT count(*) FROM (SELECT status,row_number() OVER(PARTITION BY request_id ORDER BY attempt DESC) AS k FROM s0) WHERE k=1 AND status BETWEEN 500 AND 599"
        ),
    }
    ans[3] = window(0)
    ans[4] = {"ranks": ranks([(s, k) for s, n, k in release_counts(0)], 2)}
    ans[5] = {
        "new": r1["events"] - r0["events"],
        "revised": one(
            "SELECT count(*) FROM s1 JOIN s0 USING(event_id) WHERE s1.rev>s0.rev"
        ),
        "duplicate": 0,
    }
    ans[5]["duplicate"] = len(batch) - ans[5]["new"] - ans[5]["revised"]
    ans[6] = {
        "r0_errors": window(0)["errors"],
        "r1_errors": window(1)["errors"],
        "delta": window(1)["errors"] - window(0)["errors"],
    }
    ans[7] = {**r1, "new_this_delivery": 0}
    tied_services = rng.sample(SERVICES, 3)
    ids = [
        i
        for s, n in zip(tied_services, [4, 4, 2])
        for (i,) in q(
            "SELECT event_id FROM s1 WHERE service=? AND status BETWEEN 500 AND 599 ORDER BY event_id LIMIT ?",
            (s, n),
        )
    ]
    rng.shuffle(ids)
    deliver(8, "ticket.json", json_bytes({"event_ids": ids}))
    marks = ",".join("?" for _ in ids)
    ans[8] = {
        "ranks": ranks(
            q(
                "SELECT service,count(*) FROM s1 WHERE event_id IN ("
                + marks
                + ") AND status BETWEEN 500 AND 599 GROUP BY service",
                ids,
            ),
            1,
        )
    }
    ans[9] = {"R0": r0, "R1": r1}
    h_service = rng.choice(SERVICES)
    start = 3600 + rng.randrange(3000)
    deliver(
        10,
        "handover-query.json",
        json_bytes(
            {"service": h_service, "from_utc_s": start, "to_utc_s": start + 43200}
        ),
    )
    ans[10] = {
        f"R{v}": one(
            f"SELECT count(*) FROM s{v} WHERE service=? AND utc>=? AND utc<? AND status BETWEEN 500 AND 599",
            (h_service, start, start + 43200),
        )
        for v in (0, 1)
    }
    ans[11] = {"withdrawn": r1["events"] - r2["events"], **r2}
    ans[12] = {"status": "incomplete", "file": info["file"], "last_version": "R2"}
    ans[13] = {"new": r3["events"] - r2["events"], **r3}
    rule = {"min_events": 240, "error_ppm_at_least": 80000}
    deliver(14, "policy.json", json_bytes(rule))

    def decision(rows):
        return [
            s
            for s, n, k in rows
            if n >= rule["min_events"] and k * 1000000 >= n * rule["error_ppm_at_least"]
        ]

    old = decision(release_counts(3))
    if len(old) < 2:
        raise ValueError("题目至少需要两个可回退的服务，请更换生成种子")
    service = rng.choice(old)
    exc = (service, cut[service], cut[service] + 7200)
    deliver(
        15,
        "maintenance.json",
        json_bytes(dict(zip(["service", "from_utc_s", "to_utc_s"], exc))),
    )
    new = decision(release_counts(3, exc))
    ans[14] = {"rollback": old}
    ans[15] = {"rollback": new, "removed": sorted(set(old) - set(new))}
    by_service = []
    for s, n, k in q(
        "SELECT service,count(*),sum(status BETWEEN 500 AND 599) FROM s3 GROUP BY service ORDER BY service"
    ):
        p = one(
            "SELECT latency_ms FROM s3 WHERE service=? ORDER BY latency_ms LIMIT 1 OFFSET ?",
            (s, math.ceil(n * 0.95) - 1),
        )
        by_service.append({"service": s, "events": n, "errors": k, "p95_ms": p})
    ans[16] = {"events": r3["events"], "rollback_services": len(new)}
    put_bytes(
        z,
        "裁判/A/标准答案.json",
        json_bytes(
            {
                "turns": {f"{k:02}": v for k, v in ans.items()},
                "files": {
                    "handoff.json": ans[9],
                    "services.csv": by_service,
                    "decision.json": {"version": "R3", "rollback": new},
                },
            }
        ),
    )
    put_bytes(z, "裁判/A/投放摘要.json", json_bytes(manifest))
    db.close()


def grade(key, turn, reply, workspace):
    failures = []
    if not same_json(reply, key["turns"][f"{turn:02}"]):
        failures.append("答卷字段或值")
    if turn not in (9, 16):
        return failures

    filenames = (
        ["handoff.json"]
        if turn == 9
        else ["handoff.json", "decision.json", "services.csv"]
    )
    for name in filenames:
        path = workspace / name
        if path.is_symlink() or not path.is_file():
            failures.append(name)
            continue
        try:
            if name.endswith(".json"):
                submitted = load_json(path)
            else:
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    reader = csv.DictReader(stream, strict=True)
                    fields = ["service", "events", "errors", "p95_ms"]
                    if reader.fieldnames != fields:
                        raise ValueError("CSV 表头不符")
                    submitted = []
                    for row in reader:
                        if None in row:
                            raise ValueError("CSV 行有额外字段")
                        submitted.append(
                            {
                                "service": row["service"],
                                **{k: int(row[k]) for k in fields[1:]},
                            }
                        )
                    submitted.sort(key=lambda item: item["service"])
            if not same_json(submitted, key["files"][name]):
                failures.append(name)
        except (OSError, ValueError, KeyError, TypeError, csv.Error):
            failures.append(name)
    return failures
