"""Read-only, evidence-based PVE LXC backup inventory. No archive content reads."""

import json
import os
import re
import socket
import time

from . import disks, host


def api(path, *args):
    data = json.loads(
        host.run("pvesh", "get", path, *args, "--output-format", "json", timeout=30)
    )
    if not isinstance(data, list):
        raise TypeError("Unexpected API response")
    return data


def targets(job, ct, node):
    if job.get("node") not in (None, "", node):
        return False
    if job.get("pool"):
        return None

    def members(k):
        return re.split(r"[,;\s]+", str(job.get(k, "")))

    return ct not in members("exclude") and (
        bool(int(job.get("all", 0))) or ct in members("vmid")
    )


def archive(row):
    if ("size" in row and not row["size"]) or not (row.get("ctime") or row.get("size")):
        return None
    name = row.get("volid", "")
    match = re.search(r"(?:vzdump-lxc-|(?:^|[:/])ct/)(\d+)[-/]", name)
    if not match or name.endswith((".tmp", ".log", ".notes")):
        return None
    return match[1], int(row.get("ctime") or 0)


def paths(cfg, vols, owners):
    result = []
    for dst, src in cfg["binds"].items():
        root = host.closest(src, vols)
        v = vols.get(root, {})
        result.append(
            {
                "guest": dst,
                "source": src,
                "uuid": v.get("uuid"),
                "devices": sorted(owners.get(v.get("device"), set())),
                "coverage": "outside vzdump; independent copy unverified",
            }
        )
    return result


def audit(settings, max_days=7):
    node = socket.gethostname().split(".")[0]
    prefix = f"/nodes/{node}/storage"
    errors = []

    def query(path, *args):
        try:
            return api(path, *args)
        except (*host.ERRORS, TypeError):
            errors.append(f"Cannot inspect {path}")
            return []

    scheduler = host.run("systemctl", "is-active", "pvescheduler", check=False)
    jobs = query("/cluster/backup")
    job_fields = (
        "id",
        "node",
        "storage",
        "enabled",
        "all",
        "vmid",
        "exclude",
        "pool",
        "schedule",
        "prune-backups",
    )
    jobs = [{k: j[k] for k in job_fields if k in j} for j in jobs]
    definitions = {s["storage"]: s for s in query("/storage")}
    stores = query(prefix)
    owners = disks.topology(disks.inventory())
    volumes = host.storage(settings["storage"])
    table = host.namespace()
    entries = {}
    backups = []
    for store in stores:
        if "backup" not in store.get("content", "").split(","):
            continue
        name = store["storage"]
        path = definitions.get(name, {}).get("path")
        devices = []
        if path:
            mount = table.get(host.closest(path, table))
            if mount:
                devices = sorted(owners.get(mount.device, set()))
        active = bool(int(store.get("active", 0)))
        item = {
            "store": name,
            "active": active,
            "devices": devices,
            "available_bytes": store.get("avail"),
            "lxc_archives": None,
        }
        backups.append(item)
        if not active:
            errors.append(f"Storage {name} inactive")
            continue
        before = len(errors)
        rows = query(f"{prefix}/{name}/content", "--content", "backup")
        if len(errors) > before:
            continue
        item["lxc_archives"] = 0
        for row in rows:
            parsed = archive(row)
            if parsed:
                item["lxc_archives"] += 1
                ct, stamp = parsed
                entries.setdefault(ct, []).append((stamp, name))
    guests = []
    now = time.time()
    for ct in host.ids():
        cfg = host.config(ct)
        binds = paths(cfg, volumes, owners)
        for bind in binds:
            bind["same_disk_stores"] = [
                b["store"] for b in backups if set(bind["devices"]) & set(b["devices"])
            ]
        stamp, store = max(entries.get(ct, [(0, None)]))
        age = round((now - stamp) / 86400, 2) if stamp else None
        status = (
            ("unknown" if errors else "none found")
            if not store
            else "unknown age"
            if not stamp or stamp > now
            else "stale"
            if now - stamp > max_days * 86400
            else "recent"
        )
        selected = [
            j.get("id", "unnamed")
            for j in jobs
            if int(j.get("enabled", 1)) and targets(j, ct, node)
        ]
        guests.append(
            {
                "id": ct,
                "name": cfg.get("hostname", ct),
                "jobs": selected,
                "archive": status,
                "latest": stamp or None,
                "age_days": age,
                "store": store,
                "binds": binds,
            }
        )
    warnings = []
    if scheduler != "active":
        warnings.append("PVE scheduler is not active")
    if not jobs and not any("/cluster/backup" in e for e in errors):
        warnings.append("No PVE backup jobs configured")
    if any(j.get("pool") for j in jobs):
        warnings.append("Pool job membership unverified")
    if any(g["archive"] != "recent" for g in guests):
        warnings.append(
            f"No recent LXC archive confirmed for {sum(g['archive'] != 'recent' for g in guests)} container(s)"
        )
    if any(g["binds"] for g in guests):
        warnings.append("Bind-mounted data needs separate backup evidence")
    aliases = {}
    for p, v in volumes.items():
        if os.path.basename(p).lower() in ("backup", "backups", "dump"):
            same = [
                other
                for other, w in volumes.items()
                if other != p and w["uuid"] == v["uuid"]
            ]
            if same:
                aliases[p] = same
    for p in aliases:
        warnings.append(f"{p} shares a filesystem with other data")
    return {
        "scheduler": scheduler or "unknown",
        "jobs": jobs,
        "stores": backups,
        "containers": guests,
        "max_age_days": max_days,
        "restore_test": "unverified",
        "same_filesystem": aliases,
        "errors": errors,
        "warnings": warnings,
    }
