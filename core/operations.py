"""Reliability commands. Use the same preview and confirmation flow as v2 repairs."""

from . import audit, disks, incidents, maintenance, notify, report

COMMANDS = {
    "backup": ("Audit PVE jobs, LXC archives and excluded bind mounts", ["audit"]),
    "disk": (
        "Inspect SMART, usage, kernel events and affected containers",
        ["health", "usage", "history", "dependencies"],
    ),
    "incidents": (
        "List recorded incidents or show an incident timeline",
        ["list", "show"],
    ),
    "notify": (
        "Configure optional outbound alerts",
        ["status", "setup", "test", "disable"],
    ),
    "maintenance": (
        "Pause recovery or explicitly detach a managed volume",
        ["status", "start", "end"],
    ),
}


def extend(commands):
    for name, (desc, choices) in COMMANDS.items():
        p = commands.add_parser(name, help=desc, description=desc)
        p.add_argument("action", choices=choices, nargs="?", default=choices[0])
        if name in ("disk", "incidents", "maintenance"):
            p.add_argument("target", nargs="?")
        if name == "backup":
            p.add_argument(
                "--max-age", type=int, default=7, help="Maximum archive age in days"
            )
        if name == "disk":
            p.add_argument("--days", type=int, default=30, help="Kernel history window")
        if name == "incidents":
            p.add_argument("--limit", type=int, default=30)
        if name == "maintenance":
            p.add_argument("--duration", help="Pause duration, e.g. 30m or 4h")
            p.add_argument(
                "--detach",
                action="store_true",
                help="Gracefully stop dependent LXCs and unmount this volume",
            )


def run(a, s, change):
    kind, op = a.command, a.action
    if kind == "backup":
        if a.max_age < 1:
            raise ValueError("Use a positive age in days")
        return audit.audit(s, a.max_age)
    if kind == "incidents":
        if (op == "show") != bool(a.target) or not 1 <= a.limit <= 500:
            raise ValueError("Use incidents show ID or incidents list --limit 1..500")
        return incidents.query(a.target, a.limit)
    if kind == "disk":
        if not 1 <= a.days <= 365:
            raise ValueError("Expected 1..365 days")
        if op == "health":
            return disks.health(s, a.target)
        if op == "usage":
            rows = incidents.trends(disks.usage(s))
            if a.target:
                uuid = disks.resolve(a.target, s)
                return [r for r in rows if r["uuid"] == uuid]
            return rows
        if not a.target:
            raise ValueError("Specify a disk label, UUID or configured mount")
        if op == "history":
            return disks.history(s, a.target, a.days)
        return disks.dependents(s, disks.resolve(a.target, s))
    if kind == "maintenance":
        if op != "start" and (a.duration or a.detach):
            raise ValueError("Options require maintenance start")
        if op == "status":
            if a.target:
                raise ValueError("Use maintenance status without a target")
            return maintenance.active()
        if not a.target:
            raise ValueError("Specify a target")
        return change(
            lambda apply: maintenance.manage(
                s, op, a.target, apply, a.duration, a.detach
            )
        )
    if op == "setup":
        if a.json:
            raise ValueError("Notification setup requires an interactive terminal")
        cfg = notify.proposal()
        return change(lambda apply: notify.save(cfg, apply))
    cfg = notify.load()
    if op == "status":
        return notify.summary(cfg)
    if op == "disable":
        if not cfg:
            return notify.summary({})
        return change(lambda apply: notify.save({**cfg, "enabled": False}, apply))
    return change(lambda apply: notify.test(cfg, apply))


def display(a, data):
    op = a.action
    if a.command == "backup":
        print(
            f"PVE backup audit   Scheduler {data['scheduler']}   Jobs {len(data['jobs'])}   Restore test {data['restore_test']}"
        )
        for store in data["stores"]:
            print(
                f"  {store['store']}   LXC archives {store['lxc_archives'] if store['lxc_archives'] is not None else 'unknown'}   Devices {', '.join(store['devices']) or 'unknown'}"
            )
        report.table(
            [
                "CT",
                "NAME",
                "LATEST ARCHIVE",
                "DAYS",
                "STORE",
                "JOBS",
                "BINDS OUTSIDE VZDUMP",
            ],
            [
                [
                    c["id"],
                    c["name"],
                    c["archive"],
                    c["age_days"] if c["age_days"] is not None else "-",
                    c["store"] or "-",
                    len(c["jobs"]),
                    len(c["binds"]),
                ]
                for c in data["containers"]
            ],
        )
        for c in data["containers"]:
            for b in c["binds"]:
                if b["same_disk_stores"]:
                    print(
                        f"! CT {c['id']} {b['guest']} shares disk with store(s) {', '.join(b['same_disk_stores'])}"
                    )
        for msg in data["errors"] + data["warnings"]:
            print("! " + msg)
        print(
            "Archive presence alone does not verify a restore or independent backup. See --json for individual bind paths."
        )
    elif a.command == "disk":
        if op == "health":
            report.table(
                [
                    "DEVICE",
                    "LABEL",
                    "SMART",
                    "°C",
                    "WEAR %",
                    "PENDING",
                    "REALLOC",
                    "ATA ERR",
                    "NOTES",
                ],
                [
                    [
                        r["disk"],
                        ", ".join(r["labels"]) or "-",
                        r["smart"],
                        *[
                            r.get(k) if r.get(k) is not None else "-"
                            for k in (
                                "temp_c",
                                "wear_pct",
                                "pending",
                                "reallocated",
                                "ata_errors",
                            )
                        ],
                        ", ".join(r["warnings"]) or "-",
                    ]
                    for r in data
                ],
            )
        elif op == "usage":
            report.table(
                [
                    "MOUNT",
                    "STATUS",
                    "FREE GiB",
                    "USED %",
                    "SAMPLES",
                    "GiB/DAY",
                    "DAYS LEFT",
                ],
                [
                    [
                        r[k] if r[k] is not None else "-"
                        for k in (
                            "path",
                            "state",
                            "free_gib",
                            "used_pct",
                            "samples",
                            "growth_gib_day",
                            "days_to_full",
                        )
                    ]
                    for r in data
                ],
            )
        elif op == "history":
            print(
                "Kernel observations matched to current device names and USB ports. Identities can change."
            )
            if not data:
                print("No matching entries in retained history.")
            for e in data:
                print(incidents.stamp(e["time"]), e["source"], e["kind"])
        else:
            report.table(
                ["CT", "NAME", "MOUNTS"],
                [[ct, r["name"], ", ".join(r["paths"])] for ct, r in data.items()],
            )
    elif a.command == "incidents":
        if not data:
            print("No recorded incidents.")
        for i in data:
            print(i["id"], i["started"], i["severity"], i["state"], i["title"])
            for event in i.get("timeline", []):
                print("  ", event["time"], event["message"])
    elif a.command == "maintenance" and op == "status":
        if not data:
            print("No active maintenance.")
        else:
            print(
                "Paused",
                data["target"],
                "until",
                incidents.stamp(data["expires"]) if data["expires"] else "explicit end",
            )
            print("Stopped containers", data["stopped"])
    else:
        report.display(a.command, data)
