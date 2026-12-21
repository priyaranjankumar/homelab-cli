"""Build structured reports first, then format them for the terminal."""

import ipaddress
import json
import re
import socket
from concurrent.futures import ThreadPoolExecutor

from . import access, host, maintenance, recovery, settings


def service(ct, cfg, spec, state):
    row = {"id": ct, "name": spec.get("name", cfg.get("hostname", ct)), "state": state}
    match = re.search(r"(?:^|,)ip=([0-9.]+)/", cfg.get("net0", ""))
    if match and spec.get("port"):
        ip = str(ipaddress.IPv4Address(match[1]))
        port = spec["port"]
        row["url"] = f"{spec.get('scheme', 'http')}://{ip}:{port}"
        if state == "running":
            try:
                with socket.create_connection((ip, port), timeout=1.2):
                    row["state"] = "reachable"
            except OSError:
                row["state"] = "unreachable"
    return row


def inspect(ct, s, probe=True, path=None):
    cfg = host.config(ct)
    state, pid = host.runtime(ct)
    spec = s["services"].get(ct, {})
    binds = host.inspect_mounts(cfg, host.storage(s["storage"]), pid)
    if path:
        binds = host.select_directory(path, binds, pid)
    result = {
        "id": ct,
        "hostname": cfg.get("hostname", ct),
        "state": state,
        "pid": pid,
        "lock": cfg.get("lock"),
        "pending": cfg["pending"],
        "cores": cfg.get("cores"),
        "memory": cfg.get("memory"),
        "resources": access.resources(pid),
        "mounts": binds,
        "accounts": [],
        "permissions": [],
        "issues": [],
    }
    if probe:
        result["service"] = service(ct, cfg, spec, state)
        if result["service"]["state"] == "unreachable":
            result["issues"].append("Service port unreachable")
    if not pid:
        return result
    for dst, m in binds.items():
        if m["state"] != "ok":
            result["issues"].append(f"{dst} {m['state']}")
    rules = spec.get("accounts", [])
    if not rules and binds:
        result["issues"].append("No service identity configured")
    accounts = access.identities(ct, pid, rules)
    for a in accounts:
        if a["state"] != "ok":
            result["issues"].append(f"{a.get('unit', a.get('user'))} {a['state']}")
        for dst in a.get("write", []):
            if dst not in cfg["binds"]:
                result["issues"].append(f"Unknown write target {dst}")
    result["accounts"] = accounts
    result["permissions"] = access.permissions(accounts, binds)
    for row in result["permissions"]:
        if row["action"] not in ("ok", "observe"):
            result["issues"].append(f"{row['path']} UID {row['uid']} {row['action']}")
    return result


def dashboard(s):
    volumes = host.storage(s["storage"], usage=True)
    rows = []
    for ct in host.ids():
        try:
            cfg = host.config(ct)
            state, pid = host.runtime(ct)
            mounts = host.inspect_mounts(cfg, volumes, pid)
            rows.append(
                {
                    "id": ct,
                    "name": cfg.get("hostname", ct),
                    "state": state,
                    "mounts": {k: v["state"] for k, v in mounts.items()},
                }
            )
        except host.ERRORS as e:
            rows.append({"id": ct, "name": ct, "state": str(e), "mounts": {}})
    return {
        "node": socket.gethostname(),
        "storage": volumes,
        "containers": rows,
        "recovery": recovery.status(),
        "maintenance": maintenance.active().get("target"),
    }


def services(s):
    def one(ct):
        return service(
            ct, host.config(ct), s["services"].get(ct, {}), host.runtime(ct)[0]
        )

    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(one, host.ids()))


def doctor(s):
    old = json.loads(
        host.run(str(settings.ROOT / "bin/homelab"), "_v1doctor", "--json", timeout=60)
    )
    old["dashboard"] = dashboard(s)

    def check(ct):
        try:
            return inspect(ct, s)["issues"]
        except host.ERRORS as e:
            return [str(e)]

    targets = [
        r["id"]
        for r in old["dashboard"]["containers"]
        if r["state"] == "running" and (r["mounts"] or r["id"] in s["services"])
    ]
    with ThreadPoolExecutor(3) as pool:
        old["checks"] = dict(zip(targets, pool.map(check, targets)))
    for ct, issues in old["checks"].items():
        old["warnings"].extend(f"CT {ct} {i}" for i in issues)
    for path, vol in old["dashboard"]["storage"].items():
        if vol["state"] != "ok":
            old["warnings"].append(f"{path} {vol['state']}")
    for ct in old["dashboard"]["containers"]:
        if ct["state"] not in ("running", "stopped"):
            old["warnings"].append(f"CT {ct['id']} {ct['state']}")
    if old["dashboard"]["recovery"].get("last_result") not in ("success", "", None):
        old["warnings"].append("Last recovery run failed. See homelab logs")
    if (
        s["recovery"]["uuids"]
        and old["dashboard"]["recovery"].get("ActiveState") != "active"
    ):
        old["warnings"].append("Recovery timer is inactive")
    return old


def table(header, rows):
    values = [[str(x) for x in row] for row in [header, *rows]]
    widths = [max(map(len, col)) for col in zip(*values)]
    for row in values:
        print("  ".join(x.ljust(w) for x, w in zip(row, widths)).rstrip())


def show_storage(vols):
    table(
        ["HOST MOUNT", "UUID", "FREE GiB", "TOTAL GiB", "STATE"],
        [
            [p, v["uuid"], v.get("free_gib", "-"), v.get("size_gib", "-"), v["state"]]
            for p, v in vols.items()
        ],
    )


def show_dashboard(d):
    print("HOMELAB  /  " + d["node"])
    devices = {}
    for path, v in d["storage"].items():
        devices.setdefault(v["uuid"], []).append((path, v))
    table(
        ["VOLUME", "FREE GiB", "TOTAL GiB", "MOUNTS", "HEALTH"],
        [
            [
                group[0][0],
                group[0][1].get("free_gib", "-"),
                group[0][1].get("size_gib", "-"),
                len(group),
                ", ".join(p + " " + v["state"] for p, v in group if v["state"] != "ok")
                or "ok",
            ]
            for group in devices.values()
        ],
    )
    running = sum(c["state"] == "running" for c in d["containers"])
    print(f"\n{running} of {len(d['containers'])} containers running")
    rows = []
    for c in d["containers"]:
        m = c["mounts"]
        if not m:
            continue
        issues = ", ".join(k + " " + v for k, v in m.items() if v != "ok")
        rows.append(
            [
                c["id"],
                c["name"],
                c["state"],
                f"{list(m.values()).count('ok')}/{len(m)}",
                issues or "ok",
            ]
        )
    table(["CT", "NAME", "STATE", "MOUNTS", "DETAIL"], rows)
    if d.get("maintenance"):
        print("Recovery paused for", d["maintenance"])
    rec = d["recovery"]
    print(
        f"\nRecovery  {rec.get('ActiveState', 'unknown')}   Last check  {rec.get('LastTriggerUSec', '-')}   Result  {rec.get('last_result', '-')}"
    )


def display(kind, data):
    if kind == "dashboard":
        show_dashboard(data)
    elif kind == "storage" and isinstance(data, dict):
        show_storage(data)
    elif kind == "recovery" and isinstance(data, dict):
        print(
            f"Timer  {data.get('UnitFileState', 'not installed')}  {data.get('ActiveState', '-')}"
        )
        print(f"Check every {data['interval']}s   Reboot cooldown {data['cooldown']}s")
        print(
            f"Last check  {data.get('LastTriggerUSec') or 'none'}   Result  {data['last_result']}"
        )
        print("Managed UUIDs  " + (", ".join(data["uuids"]) or "none"))
    elif kind == "services":
        table(
            ["CT", "SERVICE", "STATE", "URL"],
            [[r["id"], r["name"], r["state"], r.get("url", "-")] for r in data],
        )
    elif kind == "doctor":
        show_dashboard(data["dashboard"])
        print("\nHost and service checks")
        for msg in data["warnings"]:
            print("! " + str(msg))
        if not data["warnings"]:
            print("No warnings")
    elif kind == "inspect":
        print(
            f"CT {data['id']}  {data['hostname']}  {data['state']}   {data['cores'] or 'host'} cores   {data['memory'] or 'default'} MiB"
        )
        print(
            "Service",
            data.get("service", {}).get("state", "-"),
            data.get("service", {}).get("url", ""),
        )
        if data["resources"]:
            print(
                f"Usage  {data['resources']['memory_mib']} MiB  /  {data['resources']['cpu_seconds']} CPU seconds"
            )
        table(
            ["GUEST", "HOST", "MODE", "STATE"],
            [
                [p, m["source"], "ro" if m["readonly"] else "rw", m["state"]]
                for p, m in data["mounts"].items()
            ],
        )
        table(
            ["SERVICE", "USER", "UID", "HOST UID", "OTHER UIDs", "STATE"],
            [
                [
                    a.get("unit", "-"),
                    a.get("account", a.get("user", "-")),
                    a.get("uid", "-"),
                    a.get("host_uid", "-"),
                    a.get("workers", []),
                    a["state"],
                ]
                for a in data["accounts"]
            ],
        )
        table(
            ["PATH", "SERVICE", "HOST UID", "ACL", "DEFAULT", "ACTION"],
            [
                [r[k] for k in ("path", "unit", "uid", "access", "default", "action")]
                for r in data["permissions"]
            ],
        )
        if "discovered" in data:
            table(
                ["RUNNING UNIT", "USER", "UID", "HOST UID", "OTHER UIDs"],
                [
                    [
                        a["unit"],
                        a.get("account", "-"),
                        a.get("uid", "-"),
                        a.get("host_uid", "-"),
                        a.get("workers", []),
                    ]
                    for a in data["discovered"]
                ],
            )
        for issue in data["issues"]:
            print("! " + issue)
    elif isinstance(data, list):
        for x in data:
            print(x)
    else:
        print(json.dumps(data, indent=2))
