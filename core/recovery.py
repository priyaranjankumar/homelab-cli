"""Plan and perform targeted remounts and container reboots. Never edits ACLs."""

import contextlib
import fcntl
import os
import time
from pathlib import Path

from . import host, maintenance

STATE = Path("/run/homelab-recovery")
TIMER = "homelab-recovery.timer"
OLD = "data1-mount-retry.timer"


def status():
    fields = host.run(
        "systemctl",
        "show",
        TIMER,
        "-p",
        "ActiveState,UnitFileState,LastTriggerUSec,NextElapseUSecMonotonic",
        check=False,
    )
    result = dict(line.split("=", 1) for line in fields.splitlines() if "=" in line)
    result["last_result"] = host.run(
        "systemctl",
        "show",
        "homelab-recovery.service",
        "-p",
        "Result",
        "--value",
        check=False,
    )
    return result


@contextlib.contextmanager
def lock():
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / "lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def ready(path, vols):
    parent = host.closest(os.path.dirname(path), vols)
    return not parent or vols[parent]["state"] == "ok"


def check_unit(unit, v, vols):
    # Do not activate an unrelated replacement mount unit.
    source = host.run("systemctl", "show", unit, "--property=What", "--value")
    if (
        source in ("UUID=" + v["uuid"], "/dev/disk/by-uuid/" + v["uuid"])
        and v["root"] == "/"
    ):
        return
    if (
        source.startswith("/dev/")
        and v["root"] == "/"
        and os.path.realpath(source)
        == os.path.realpath("/dev/disk/by-uuid/" + v["uuid"])
    ):
        return
    for path, parent in vols.items():
        if (
            parent["uuid"] == v["uuid"]
            and parent["root"] == "/"
            and parent["state"] == "ok"
        ) and os.path.normpath(path + v["root"]) == source:
            return
    raise ValueError(f"Unexpected source for {unit}")


def remount(settings, apply, events, relevant=None):
    vols = host.storage(settings["storage"])
    allowed = settings["recovery"]["uuids"]
    for path in sorted(vols, key=lambda p: (vols[p]["root"] != "/", p.count("/"), p)):
        v = vols[path]
        if v["uuid"] not in allowed or (
            relevant is not None and v["uuid"] not in relevant
        ):
            continue
        if v["state"] == "ok":
            continue
        if v["state"] != "missing" or not ready(path, vols):
            events.append(f"Deferred {path} ({v['state']}, check host mounts)")
            continue
        if v["root"] != "/" and not any(
            m["uuid"] == v["uuid"] and m["root"] == "/" and m["state"] == "ok"
            for m in vols.values()
        ):
            events.append(f"Deferred {path} until disk root is verified")
            continue
        unit = host.run("systemd-escape", "--path", "--suffix=mount", path)
        try:
            check_unit(unit, v, vols)
        except host.ERRORS as ex:
            events.append(f"Failed source validation {ex}")
            continue
        events.append(("Mount " if apply else "Would mount ") + unit)
        if apply:
            try:
                host.run("systemctl", "start", unit, timeout=120)
            except host.ERRORS as ex:
                events.append(f"Failed {unit} {ex}")
            vols = host.storage(settings["storage"])
            if vols[path]["state"] != "ok":
                events.append(f"Failed verification for {path}")
    return vols


def decision(ct, vols, allowed):
    cfg = host.config(ct)
    deps = host.dependencies(cfg, vols)
    watched = {p: m for p, m in deps.items() if m["uuid"] in allowed}
    if not watched:
        return "unmanaged", None
    if cfg.get("lock") or cfg["pending"]:
        return "deferred (lock or pending changes)", None
    state, pid = host.runtime(ct)
    if not pid:
        return state, None
    # Even unrelated configured disks must be ready before a reboot.
    bases = {m["base"] for m in deps.values()}
    for base in bases:
        if vols[base]["state"] != "ok" or not ready(base, vols):
            return f"deferred (host {base})", None
    mounts = host.inspect_mounts(cfg, vols, pid)
    bad = [
        p
        for p in watched
        if mounts[p]["state"] in ("shutdown", "wrong source", "missing")
    ]
    if any(
        mounts[p]["state"] not in ("ok", "shutdown", "wrong source", "missing")
        for p in watched
    ):
        return "deferred (ambiguous or read-only filesystem)", None
    if not bad:
        return (
            f"healthy ({len(watched)} {'mount' if len(watched) == 1 else 'mounts'})",
            None,
        )
    # A reboot would remount every bind, so check all local sources first.
    if len(deps) != len(cfg["binds"]):
        return "deferred (unmanaged bind)", None
    for target in deps:
        src = deps[target]["source"]
        if not os.path.isdir(src) or os.path.realpath(src) != src:
            return f"deferred (missing or indirect source {src})", None
    generation = ",".join(
        sorted({str(vols[v["base"]]["mount_id"]) for v in watched.values()})
    )
    return "stale " + ", ".join(bad), (pid, generation, cfg, bad)


def recover_one(ct, settings, vols, apply, events):
    policy = settings["recovery"]

    def recheck():
        return decision(ct, host.storage(settings["storage"]), policy["uuids"])

    state, token = decision(ct, vols, policy["uuids"])
    if state == "unmanaged":
        return
    events.append(f"CT {ct} {state}")
    if not token:
        return
    marker = STATE / ct
    if marker.exists():
        mid, stamp = marker.read_text().split()
        if mid == token[1] and time.monotonic() - float(stamp) < policy["cooldown"]:
            events.append(f"Deferred CT {ct} (reboot cooldown)")
            return
    if not apply:
        events.append(f"Would reboot CT {ct}")
        return
    time.sleep(3)
    if recheck()[1] != token:
        events.append(f"Deferred CT {ct} (state changed)")
        return
    marker.write_text(f"{token[1]} {time.monotonic()}\n")
    events.append(f"Reboot CT {ct}")
    host.run("pct", "reboot", ct, "--timeout", "90", timeout=180)
    for _ in range(20):
        if recheck()[0].startswith("healthy") and host.runtime(ct)[1] != token[0]:
            events.append(f"Verified CT {ct} mounts")
            verify_services(ct, settings, events)
            return
        time.sleep(2)
    raise RuntimeError(f"CT {ct} verification failed")


def verify_services(ct, settings, events):
    units = {
        a["unit"]
        for a in settings["services"].get(ct, {}).get("accounts", [])
        if a.get("unit")
    }
    if units:
        for _ in range(12):
            try:
                states = host.run(
                    "pct",
                    "exec",
                    ct,
                    "--",
                    "systemctl",
                    "is-active",
                    *sorted(units),
                    check=False,
                ).splitlines()
                if len(states) == len(units) and all(x == "active" for x in states):
                    events.append(f"Verified CT {ct} active services")
                    return
            except host.ERRORS:
                pass
            time.sleep(3)
        events.append(f"Failed CT {ct} service check after reboot")


def execute(settings, apply=False, ct=None):
    events = []
    with lock() if apply else contextlib.nullcontext():
        relevant = None
        if ct:
            deps = host.dependencies(host.config(ct), settings["storage"])
            relevant = {row["uuid"] for row in deps.values()}
        hold = maintenance.active()
        if hold:
            events.append(f"Maintenance active for {hold['target']}")
            if hold["uuid"]:
                relevant = (
                    set(settings["recovery"]["uuids"]) if relevant is None else relevant
                ) - {hold["uuid"]}
        vols = remount(settings, apply, events, relevant)
        for num in [ct] if ct else host.ids():
            try:
                if maintenance.affected(num, settings, hold):
                    events.append(f"CT {num} deferred (maintenance)")
                    continue
                recover_one(num, settings, vols, apply, events)
            except host.ERRORS as ex:
                events.append(f"Failed CT {num} {ex}")
    return events
