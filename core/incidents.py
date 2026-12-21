"""Collect state transitions locally, separate from storage recovery."""

import contextlib
import datetime as dt
import json
import re
import sqlite3
import time

from . import disks, host, maintenance, notify

DB = maintenance.BASE / "history.sqlite3"


def stamp(ts):
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


@contextlib.contextmanager
def connect(write=False):
    if not write and not DB.exists():
        yield None
        return
    if write:
        DB.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(DB) if write else DB.as_uri() + "?mode=ro", uri=not write, timeout=3
    )
    conn.row_factory = sqlite3.Row
    try:
        if write:
            DB.chmod(0o600)
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS incidents (
             id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, title TEXT, severity TEXT,
             started INTEGER, ended INTEGER, state TEXT);
            CREATE UNIQUE INDEX IF NOT EXISTS active_key ON incidents(key) WHERE state='open';
            CREATE TABLE IF NOT EXISTS timeline (incident INTEGER, ts INTEGER, message TEXT);
            CREATE TABLE IF NOT EXISTS samples (ts INTEGER, uuid TEXT, data TEXT, PRIMARY KEY(ts,uuid));
            CREATE TABLE IF NOT EXISTS kernel (cursor TEXT PRIMARY KEY, ts INTEGER);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER);
            """)
            conn.execute("BEGIN IMMEDIATE")
        with conn:
            yield conn
    finally:
        conn.close()


def transition(db, key, title, level, problem, now, changes):
    row = db.execute(
        "select * from incidents where key=? and state='open'", (key,)
    ).fetchone()
    if not row and problem:
        iid = db.execute(
            "insert into incidents(key,title,severity,started,state) values (?,?,?,?,'open')",
            (key, title, level, now),
        ).lastrowid
        message = title
    elif row and not problem:
        iid = row["id"]
        db.execute(
            "update incidents set state='resolved',ended=? where id=?", (now, iid)
        )
        level = row["severity"]
        message = "Recovered: " + row["title"]
    elif row and problem:
        last = db.execute(
            "select message from timeline where incident=? order by rowid desc limit 1",
            (row["id"],),
        ).fetchone()
        if last and last[0] == title:
            return
        iid = row["id"]
        message = title
    else:
        return
    db.execute("insert into timeline values (?,?,?)", (iid, now, message))
    changes.append((level, f"INC-{iid:04d} {message}"))


def record(db, events, now, changes):
    for line in events:
        match = re.match(r"(?:Failed |Reboot |Verified )?CT (\d+)\b", line)
        if not match:
            continue
        ct = match[1]
        key = "ct:" + ct
        if line.startswith(f"Failed CT {ct} service check"):
            transition(
                db,
                "services:" + ct,
                f"CT {ct} service check failed",
                "critical",
                True,
                now,
                changes,
            )
        elif line == f"Verified CT {ct} active services":
            transition(db, "services:" + ct, "", "critical", False, now, changes)
        elif "stale " in line or line.startswith("Failed CT"):
            transition(
                db,
                key,
                f"CT {ct} "
                + ("mounts stale" if "stale " in line else "recovery failed"),
                "critical",
                True,
                now,
                changes,
            )
        elif line.startswith(f"CT {ct} healthy") or line == f"Verified CT {ct} mounts":
            transition(db, key, "", "critical", False, now, changes)
        elif line == f"Reboot CT {ct}":
            db.execute(
                "insert into timeline select id,?,? from incidents where key=? and state='open'",
                (now, "Graceful reboot requested", key),
            )


def kernel_events(db, items, changes, now):
    for item in items:
        if not db.execute(
            "insert or ignore into kernel values (?,?)", (item["cursor"], item["time"])
        ).rowcount:
            continue
        title = f"{item['kind']} on {item['source']}"
        iid = db.execute(
            "insert into incidents(key,title,severity,started,state) values(?,?,'warning',?,'observed')",
            ("kernel", title, item["time"]),
        ).lastrowid
        db.execute("insert into timeline values (?,?,?)", (iid, item["time"], title))
        if now - item["time"] < 600:
            changes.append(("warning", f"INC-{iid:04d} {title}"))


def samples(db, rows, health, now, changes):
    for row in rows:
        uuid = row["uuid"]
        if row["state"] != "ok":
            continue
        db.execute(
            "insert or replace into samples values(?,?,?)", (now, uuid, json.dumps(row))
        )
        transition(
            db,
            "usage:" + uuid,
            f"High usage on {row['path']}",
            "warning",
            row["used_pct"] >= 90,
            now,
            changes,
        )
    for disk in health:
        key = "smart:" + ",".join(disk["uuids"] or [disk["disk"]])
        if disk["smart"] == "unknown":
            continue
        level = (
            "critical"
            if disk["smart"] == "fail"
            or "critical SMART status" in disk["warnings"]
            or disk.get("pending")
            or disk.get("uncorrectable")
            else "warning"
        )
        warnings = [w for w in disk["warnings"] if not w.startswith("historical")]
        transition(
            db,
            key,
            f"{disk['disk']} " + ", ".join(warnings),
            level,
            bool(warnings),
            now,
            changes,
        )
    db.execute("insert or replace into meta values ('last_sample',?)", (now,))


def collect(s, events):
    now = int(time.time())
    hold = maintenance.active()
    changes = []
    with connect(True) as db:
        record(db, events, now, changes)
        for uuid in s["recovery"]["uuids"]:
            if uuid == hold.get("uuid"):
                continue
            roots = {p: v for p, v in s["storage"].items() if v["uuid"] == uuid}
            broken = [p for p, v in host.storage(roots).items() if v["state"] != "ok"]
            transition(
                db,
                "mount:" + uuid,
                "Storage unavailable " + ", ".join(broken),
                "critical",
                bool(broken),
                now,
                changes,
            )
        row = db.execute("select value from meta where key='last_sample'").fetchone()
        due = not row or now - row[0] >= 3600
        cutoff = now - 90 * 86400
        db.execute("delete from samples where ts<?", (cutoff,))
        db.execute("delete from kernel where ts<?", (now - 3 * 86400,))
        db.execute("delete from incidents where started<? and state!='open'", (cutoff,))
        db.execute(
            "delete from timeline where incident not in (select id from incidents)"
        )
    # Slow probes are outside the recovery lock and the main incident transaction.
    warnings = []
    try:
        items = disks.kernel()
        with connect(True) as db:
            kernel_events(db, items, changes, now)
    except host.ERRORS:
        warnings.append("Kernel history unavailable")
    if due and not hold:
        try:
            usage = disks.usage(s)
            health = disks.health(s)
            with connect(True) as db:
                samples(db, usage, health, now, changes)
        except host.ERRORS:
            warnings.append("Disk sampling unavailable")
    if changes:
        try:
            notify.deliver(changes)
        except (RuntimeError, ValueError, OSError, TypeError):
            warnings.append("Notification failed; inspect homelab notify status")
    return warnings


def query(number=None, limit=30):
    with connect() as db:
        if db is None:
            return []
        if number:
            match = re.fullmatch(r"(?:INC-)?(\d+)", number, re.IGNORECASE)
            if not match:
                raise ValueError("Expected incident number or INC-0001")
            rows = db.execute(
                "select * from incidents where id=?", (int(match[1]),)
            ).fetchall()
            if not rows:
                raise ValueError("No such incident")
        else:
            rows = db.execute(
                "select * from incidents order by started desc,id desc limit ?",
                (limit,),
            ).fetchall()
        result = []
        for r in rows:
            item = {
                "id": f"INC-{r['id']:04d}",
                "state": r["state"],
                "title": r["title"],
                "severity": r["severity"],
                "started": stamp(r["started"]),
                "ended": stamp(r["ended"]) if r["ended"] else None,
            }
            if number:
                item["timeline"] = [
                    {"time": stamp(e["ts"]), "message": e["message"]}
                    for e in db.execute(
                        "select * from timeline where incident=? order by rowid",
                        (r["id"],),
                    )
                ]
            result.append(item)
        return result


def trends(rows):
    with connect() as db:
        for item in rows:
            item.update(samples=0, days_to_full=None, growth_gib_day=None)
            if not db or item["state"] != "ok":
                continue
            series = db.execute(
                "select ts,data from samples where uuid=? and ts>=? order by ts",
                (item["uuid"], int(time.time()) - 30 * 86400),
            ).fetchall()
            item["samples"] = len(series)
            if len(series) < 3 or series[-1]["ts"] - series[0]["ts"] < 86400:
                continue
            growth = (
                (
                    json.loads(series[0]["data"])["free_bytes"]
                    - json.loads(series[-1]["data"])["free_bytes"]
                )
                * 86400
                / (series[-1]["ts"] - series[0]["ts"])
            )
            item["growth_gib_day"] = round(growth / 2**30, 3)
            if growth > 0:
                item["days_to_full"] = round(item["free_bytes"] / growth, 1)
    return rows
