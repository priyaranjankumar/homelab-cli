"""Local block topology, non-waking SMART reads, capacity and kernel evidence."""

import json
import os
import re

from . import host


def inventory():
    fields = "NAME,KNAME,PATH,TYPE,MAJ:MIN,TRAN,SIZE,ROTA,FSTYPE,UUID,LABEL"
    return json.loads(
        host.run("lsblk", "--json", "--bytes", "--tree", "--output", fields)
    )["blockdevices"]


def walk(node):
    yield node
    for child in node.get("children", []):
        yield from walk(child)


def topology(tree):
    owners = {}
    for disk in tree:
        if disk["type"] != "disk":
            continue
        for child in walk(disk):
            owners.setdefault(child["maj:min"], set()).add(disk["path"])
    return owners


def resolve(target, settings):
    """Resolve a label, configured host mount or UUID, never a recycled /dev/sdX."""
    roots = settings["storage"]
    if target in roots:
        return roots[target]["uuid"]
    known = {v["uuid"] for v in roots.values()}
    if target in known:
        return target
    matches = {
        row["uuid"]
        for d in inventory()
        for row in walk(d)
        if row.get("label") == target and row.get("uuid") in known
    }
    matches.update(v["uuid"] for v in roots.values() if v.get("label") == target)
    if len(matches) != 1:
        raise ValueError(
            "Unknown or ambiguous disk. Specify its configured UUID or mount path."
        )
    return matches.pop()


def dependents(settings, uuid):
    result = {}
    for ct in host.ids():
        cfg = host.config(ct)
        paths = [
            p
            for p, m in host.dependencies(cfg, settings["storage"]).items()
            if m["uuid"] == uuid
        ]
        if paths:
            result[ct] = {"name": cfg.get("hostname", ct), "paths": paths}
    return result


def smart_values(data):
    health = data.get("smart_status", {}).get("passed")
    status = data.get("smartctl", {}).get("exit_status", 0)
    nv = data.get("nvme_smart_health_information_log", {})
    ata = data.get("ata_smart_error_log", {}).get("summary", {})
    attrs = {
        a.get("id"): a.get("raw", {}).get("value")
        for a in data.get("ata_smart_attributes", {}).get("table", [])
    }
    values = {
        "smart": "pass" if health is True else "fail" if health is False else "unknown",
        "temp_c": data.get("temperature", {}).get("current"),
        "power_on_hours": data.get("power_on_time", {}).get("hours"),
        "wear_pct": nv.get("percentage_used"),
        "media_errors": nv.get("media_errors"),
        "ata_errors": ata.get("count"),
        "last_ata_error_hour": next(
            (e.get("lifetime_hours") for e in ata.get("table", [])), None
        ),
        "reallocated": attrs.get(5),
        "pending": attrs.get(197),
        "uncorrectable": attrs.get(198),
        "crc_errors": attrs.get(199),
    }
    warnings = []
    if health is False or status & 8 or nv.get("critical_warning"):
        warnings.append("critical SMART status")
    if status & 16:
        warnings.append("SMART attribute threshold exceeded")
    if status & 32:
        warnings.append("past SMART threshold event")
    if status & 64 or ata.get("count"):
        warnings.append("historical device errors")
    if status & 128:
        warnings.append("self-test log entries")
    if status & 7 or health is None:
        warnings.append("partial or unavailable SMART data")
    for key in (
        "pending",
        "uncorrectable",
        "reallocated",
        "media_errors",
        "crc_errors",
    ):
        if values[key]:
            warnings.append(key.replace("_", " ") + " recorded")
    if (values["wear_pct"] or 0) >= 90:
        warnings.append("NVMe wear at least 90%")
    if (values["temp_c"] or 0) >= data.get("temperature", {}).get(
        "critical_limit_max", 70
    ):
        warnings.append("high temperature")
    return {**values, "warnings": warnings}


def smart(path):
    try:
        raw = host.run(
            "smartctl", "-n", "standby", "-a", "-j", path, timeout=8, check=False
        )
        return smart_values(json.loads(raw))
    except host.ERRORS:
        return {"smart": "unknown", "warnings": ["SMART unavailable or disk asleep"]}


def port(disk):
    path = os.path.realpath("/sys/class/block/" + disk["kname"] + "/device")
    matches = re.findall(r"/(\d+-[\d.]+)/", path)
    return matches[-1] if matches else None


def health(settings, target=None):
    rows = []
    uuid = resolve(target, settings) if target else None
    for d in inventory():
        if d["type"] != "disk":
            continue
        members = list(walk(d))
        uuids = sorted(
            {n.get("uuid") for n in members if n.get("uuid")}
            & {v["uuid"] for v in settings["storage"].values()}
        )
        if uuid and uuid not in uuids:
            continue
        labels = sorted({n.get("label") for n in members if n.get("label")})
        rows.append(
            {
                "disk": d["path"],
                "labels": labels,
                "transport": d.get("tran"),
                "usb_port": port(d),
                "uuids": uuids,
                **smart(d["path"]),
            }
        )
    found = {u for r in rows for u in r["uuids"]}
    for u in {v["uuid"] for v in settings["storage"].values()} - found:
        if (not uuid or uuid == u) and not host.device(u):
            rows.append(
                {
                    "disk": u,
                    "labels": [],
                    "uuids": [u],
                    "smart": "unknown",
                    "warnings": ["disk offline"],
                }
            )
    return rows


def usage(settings):
    vols = host.storage(settings["storage"], usage=True)
    result = {}
    for path, v in vols.items():
        if v["root"] != "/" or v["uuid"] in result:
            continue
        row = {
            "uuid": v["uuid"],
            "path": path,
            "state": v["state"],
            "used_pct": None,
            "size_gib": v.get("size_gib"),
            "free_gib": v.get("free_gib"),
        }
        if v["state"] == "ok":
            fs = os.statvfs(path)
            row.update(
                free_bytes=fs.f_bavail * fs.f_frsize,
                used_pct=round(100 * (1 - fs.f_bfree / max(1, fs.f_blocks)), 1),
            )
        result[v["uuid"]] = row
    return list(result.values())


def kernel(hours=24):
    # Keep only event type and device. A reused port or device name is not a UUID.
    match = r"USB disconnect|I/O error, dev |EXT4-fs (error|warning)|shut down requested|reset (high-speed|SuperSpeed)"
    raw = host.run(
        "journalctl",
        "--no-pager",
        "-o",
        "json",
        "-n",
        "500",
        "--since",
        f"{hours} hours ago",
        "--grep",
        match,
        "_TRANSPORT=kernel",
        timeout=12,
        check=False,
    )
    events = []
    for line in raw.splitlines():
        if not line.startswith("{"):
            continue
        item = json.loads(line)
        msg = item.get("MESSAGE", "")
        if not isinstance(msg, str):
            continue
        usb = re.search(
            r"usb ([0-9.-]+): (USB disconnect|reset (?:high-speed|SuperSpeed))", msg
        )
        blk = re.search(
            r"(?:dev |device |EXT4-fs \()((?:sd[a-z]|nvme\d+n\d+|dm-\d+)\d*)\b", msg
        )
        if not (usb or blk):
            continue
        kind = (
            usb[2] if usb else "I/O error" if "I/O error" in msg else "filesystem event"
        )
        events.append(
            {
                "time": int(item["__REALTIME_TIMESTAMP"]) // 1000000,
                "source": (usb or blk)[1],
                "kind": kind,
                "cursor": item["__CURSOR"],
            }
        )
    return events


def history(settings, target, days):
    info = health(settings, target)
    if not info:
        raise ValueError("Disk not found")
    keys = {r.get("usb_port") for r in info}
    roots = {r["disk"].removeprefix("/dev/") for r in info}
    return [
        {k: v for k, v in e.items() if k != "cursor"}
        for e in kernel(days * 24)
        if e["source"] in keys
        or any(re.fullmatch(re.escape(r) + r"p?\d*", e["source"]) for r in roots)
    ]
