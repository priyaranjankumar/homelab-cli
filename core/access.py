"""Resolve each service independently. Worker discovery never authorizes a grant."""

import os
import re

from . import host

# Read FSUIDs from the main process and its service cgroup. Guest output is data.
PROBE = r"""
for rule do
    unit=${rule%%:*}
    user=${rule#*:}
    pid=""
    if [ -n "$unit" ]; then
        unit=${unit%.service}.service
        pid=$(systemctl show -p MainPID --value -- "$unit" 2>/dev/null)
        if ! [ "${pid:-0}" -gt 0 ] 2>/dev/null; then echo inactive; continue; fi
    fi
    if [ -n "$user" ]; then
        case "$user" in
          *[!0-9]*) main=$(id -u -- "$user" 2>/dev/null) ;;
          *) main=$user ;;
        esac
    else
        main=$(awk '/^Uid:/ {print $5}' "/proc/$pid/status" 2>/dev/null)
    fi
    if [ -z "$main" ]; then echo unresolved; continue; fi
    name=$(getent passwd "$main" 2>/dev/null | cut -d: -f1)
    printf '%s %s' "$main" "${name:-unknown}"
    if [ -n "$pid" ]; then
        cg=$(systemctl show -p ControlGroup --value -- "$unit")
        file=/sys/fs/cgroup$cg/cgroup.procs
        if [ -n "$cg" ] && [ -r "$file" ]; then
            awk '/^Uid:/ {seen[$5]=1} END {for (i in seen) printf " %s",i}' $(sed 's|.*|/proc/&/status|' "$file") </dev/null 2>/dev/null
        fi
    fi
    echo
done
"""


def mapped(uid, text):
    for row in text.splitlines():
        first, base, count = map(int, row.split())
        if first <= uid < first + count:
            return base + uid - first
    raise ValueError(f"UID {uid} is outside the live map")


def identities(ct, pid, rules):
    if not rules or not pid:
        return []
    mapping = (host.PROC / pid / "uid_map").read_text()
    args = [str(r.get("unit", "")) + ":" + str(r.get("user", "")) for r in rules]
    data = host.run(
        "pct", "exec", ct, "--", "sh", "-c", PROBE, "sh", *args, timeout=25
    ).splitlines()
    if len(data) != len(args):
        raise RuntimeError("Unexpected service probe output")
    result = []
    for rule, line in zip(rules, data):
        item = dict(rule)
        if line in ("inactive", "unresolved"):
            item.update(state=line)
        elif re.fullmatch(r"[0-9]+ [a-zA-Z0-9_.@-]+( [0-9]+)*", line):
            uid, name, *workers = line.split()
            item.update(
                uid=int(uid),
                account=name,
                host_uid=mapped(int(uid), mapping),
                state="ok",
                workers=sorted(set(map(int, workers)) - {int(uid)}),
            )
            if item["workers"] and "user" not in rule:
                item["state"] = "select worker"
        else:
            raise RuntimeError("Unexpected identity data")
        result.append(item)
    return result


def mode(acl, owner, uid, default=False):
    prefix = "default:" if default else ""
    if not default and uid == owner:
        return acl["user:"]
    perms = acl.get(prefix + "user:" + str(uid), "---")
    mask = acl.get(prefix + "mask:", "rwx")
    return "".join(x if y != "-" else "-" for x, y in zip(perms, mask))


def read(path):
    data = host.run("getfacl", "-cpnE", "--", path)
    acl = dict(line.rsplit(":", 1) for line in data.splitlines() if line)
    return os.stat(path).st_uid, acl


def permissions(accounts, binds):
    result = []
    for dst, m in binds.items():
        if m["state"] != "ok" or not accounts:
            continue
        owner, acl = read(m["source"])
        for a in accounts:
            if "host_uid" not in a:
                continue
            uid = a["host_uid"]
            access = mode(acl, owner, uid)
            default = mode(acl, owner, uid, True)
            scoped = m.get("scope", dst) in a.get("write", [])
            action = "observe"
            if scoped:
                if m["readonly"]:
                    action = "read-only"
                elif a["state"] != "ok":
                    action = "review user"
                elif access == default == "rwx":
                    action = "ok"
                elif any(
                    acl.get(k, "rwx") != "rwx" for k in ("mask:", "default:mask:")
                ):
                    action = "review mask"
                elif uid == 0:
                    action = "review privileged root"
                else:
                    action = "grant"
            result.append(
                {
                    "path": dst,
                    "unit": a.get("unit", a.get("user")),
                    "uid": uid,
                    "access": access,
                    "default": default,
                    "action": action,
                }
            )
    return result


def changes(rows, binds):
    return sorted(
        {(binds[r["path"]]["source"], r["uid"]) for r in rows if r["action"] == "grant"}
    )


def grant(path, uid):
    if path == "/" or os.path.realpath(path) != path or not os.path.isdir(path):
        raise ValueError("Unsafe grant target")
    owner, acl = read(path)
    if any(acl.get(k, "rwx") != "rwx" for k in ("mask:", "default:mask:")):
        raise ValueError("Mask changed")
    entry = "" if owner == uid else str(uid)
    host.run("setfacl", "-P", "-m", f"u:{entry}:rwx,d:u:{uid}:rwx", "--", path)
    owner, acl = read(path)
    if any(mode(acl, owner, uid, d) != "rwx" for d in (False, True)):
        raise RuntimeError("ACL verification failed")


def resources(pid):
    if not pid:
        return {}
    try:
        line = next(
            x
            for x in (host.PROC / pid / "cgroup").read_text().splitlines()
            if x.startswith("0::")
        )
        group = host.Path("/sys/fs/cgroup") / line[3:].lstrip("/")
        if group.name == "init.scope":
            group = group.parent
        if group.name == "ns":
            group = group.parent
        stats = dict(x.split() for x in (group / "cpu.stat").read_text().splitlines())
        return {
            "memory_mib": round(int((group / "memory.current").read_text()) / 2**20, 1),
            "cpu_seconds": round(int(stats["usage_usec"]) / 1e6, 1),
        }
    except (OSError, StopIteration, ValueError, KeyError):
        return {}


def candidates(ct):
    """Report live service identities without authorizing any of them."""
    _, pid = host.runtime(ct)
    if not pid:
        return []
    names = host.run(
        "pct",
        "exec",
        ct,
        "--",
        "systemctl",
        "list-units",
        "--no-legend",
        "--plain",
        "--no-pager",
        "--type=service",
        "--state=running",
    )
    rules = [
        {"unit": line.split()[0].removesuffix(".service")}
        for line in names.splitlines()
        if re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service\s", line)
    ]
    return identities(ct, pid, rules)
