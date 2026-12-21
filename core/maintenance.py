"""Persistent, scoped recovery holds. Detaching a disk always requires a separate explicit flag."""

import contextlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from . import disks, host

BASE = Path("/var/lib/homelab")
FILE = BASE / "maintenance.json"


def active():
    try:
        record = json.loads(FILE.read_text())
    except FileNotFoundError:
        return {}
    if not record:
        return {}
    if not record["detach"] and record["expires"] and record["expires"] <= time.time():
        return {}
    return record


def write(record):
    FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=FILE.parent, mode="w", delete=False) as f:
        json.dump(record, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, FILE)


def affected(ct, settings, record=None):
    if record is None:
        record = active()
    if not record:
        return False
    if record.get("ct"):
        return record["ct"] == ct
    return any(
        row["uuid"] == record["uuid"]
        for row in host.dependencies(host.config(ct), settings["storage"]).values()
    )


def seconds(duration):
    if duration is None:
        return None
    match = re.fullmatch(r"([1-9]\d{0,4})([mhd])", duration)
    if not match:
        raise ValueError("Use a duration such as 30m, 4h or 1d")
    return int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]


def busy(root):
    check = subprocess.run(
        ["fuser", "-mM", root], capture_output=True, text=True, timeout=10, check=False
    )
    if check.returncode not in (0, 1) or (
        check.returncode == 1 and check.stderr.strip()
    ):
        raise RuntimeError("Open-file check unavailable")
    return check.returncode == 0


def verify_targets(record, settings):
    uuid = record["uuid"]
    if uuid not in settings["recovery"]["uuids"]:
        raise ValueError("Detach requires a recovery-managed UUID")
    vols = host.storage(settings["storage"])
    targets = {p: v for p, v in vols.items() if v["uuid"] == uuid}
    roots = [p for p, v in targets.items() if v["root"] == "/"]
    if len(roots) != 1 or any(v["state"] != "ok" for v in targets.values()):
        raise ValueError("Expected one healthy disk root and all configured binds")
    root = roots[0]
    table = host.namespace()
    dev = targets[root]["device"]
    if any(
        p not in targets
        and ((m and m.device == dev) or any(host.under(p, t) for t in targets))
        for p, m in table.items()
    ):
        raise ValueError("Additional mounts detected. Review manually.")
    for p in targets:
        if not p.startswith(("/srv/", "/mnt/")):
            raise ValueError("Detach limited to dedicated data paths")
        unit = host.run("systemd-escape", "--path", "--suffix=mount", p)
        if host.run("systemctl", "is-active", unit, check=False) != "active":
            raise ValueError(f"Inactive unit for {p}")
    return root, targets


def detach_drive(record, settings):
    # Persist progress after each successful stop so end can resume a partial operation.
    for ct in record["running"]:
        cfg = host.config(ct)
        if (
            cfg.get("lock")
            or cfg["pending"]
            or cfg["binds"] != record["bindings"][ct]
            or host.runtime(ct)[0] != "running"
        ):
            raise RuntimeError(f"CT {ct} changed. Run maintenance end after review.")
        check_sources(ct, cfg, settings)
        host.run(
            "pct", "shutdown", ct, "--timeout", "90", "--forceStop", "0", timeout=120
        )
        if host.runtime(ct)[0] != "stopped":
            raise RuntimeError(f"CT {ct} still active")
        record["stopped"].append(ct)
        write(record)
    if any(
        host.runtime(ct)[0] != "stopped"
        for ct in disks.dependents(settings, record["uuid"])
    ):
        raise RuntimeError("Container state changed. Use maintenance end after review.")
    root, targets = verify_targets(record, settings)
    if busy(root):
        raise RuntimeError(
            "Disk busy. No unmount attempted. Use maintenance end to resume."
        )
    host.run("sync", "-f", root, timeout=90)
    for path in sorted(targets, key=lambda p: (p == root, -p.count("/"))):
        if (
            host.storage(settings["storage"])[path]["mount_id"]
            != targets[path]["mount_id"]
        ):
            raise RuntimeError("Mount changed during maintenance")
        # Do not use a forced or lazy unmount, or stop unrelated systemd dependents.
        host.run("umount", "--", path, timeout=60)
        if path in host.namespace():
            raise RuntimeError(f"{path} is still mounted")
    if any(
        m and m.device == targets[root]["device"] for m in host.namespace().values()
    ):
        raise RuntimeError("Volume still mounted")
    record["detached"] = True
    write(record)


def check_sources(ct, cfg, settings):
    vols = host.storage(settings["storage"])
    deps = host.dependencies(cfg, vols)
    if len(deps) != len(cfg["binds"]) or any(
        vols[v["base"]]["state"] != "ok"
        or not os.path.isdir(v["source"])
        or os.path.realpath(v["source"]) != v["source"]
        for v in deps.values()
    ):
        raise RuntimeError(
            f"CT {ct} storage incomplete or indirect. Check all bind sources."
        )
    return vols


def resume(record, settings, events):
    from . import recovery

    uuid = record["uuid"]
    recovery.remount(settings, True, events, {uuid})
    verify_targets(record, settings)
    for ct in list(record["stopped"]):
        cfg = host.config(ct)
        if cfg["binds"] != record["bindings"][ct] or cfg.get("lock") or cfg["pending"]:
            raise RuntimeError(f"CT {ct} configuration changed. Hold retained.")
        vols = check_sources(ct, cfg, settings)
        if host.runtime(ct)[0] == "stopped":
            host.run("pct", "start", ct, timeout=180)
        state, pid = host.runtime(ct)
        if state != "running" or any(
            m["state"] != "ok" for m in host.inspect_mounts(cfg, vols, pid).values()
        ):
            raise RuntimeError(f"CT {ct} failed verification. Hold retained.")
        recovery.verify_services(ct, settings, events)
        if any(e.startswith("Failed") for e in events):
            raise RuntimeError("Service verification failed. Hold retained.")
        record["stopped"].remove(ct)
        write(record)
        events.append(f"Verified CT {ct}")


def manage(s, action, target, apply, duration=None, detach=False):
    from . import recovery

    with recovery.lock() if apply else contextlib.nullcontext():
        old = active()
        if action == "end":
            if not old or target not in (old["target"], old.get("uuid")):
                raise ValueError("Specify the current maintenance target")
            events = []
            if old["detach"]:
                events.append(
                    f"Remount {target} and resume only these stopped LXCs: {old['stopped']}"
                )
                if apply:
                    resume(old, s, events)
            if apply:
                write({})
            events.append(f"Resume recovery for {target}")
            return events
        if old:
            raise ValueError("End current maintenance before starting another")
        if not target:
            raise ValueError("Specify an LXC ID, disk label, mount or UUID")
        ttl = seconds(duration)
        if target.isdecimal():
            if target not in host.ids():
                raise ValueError("Unknown container")
            uuid = None
            ids = [target]
        else:
            uuid = disks.resolve(target, s)
            ids = sorted(disks.dependents(s, uuid))
        record = {
            "target": target,
            "ct": None if uuid else target,
            "uuid": uuid,
            "detach": detach,
            "stopped": [],
            "expires": int(time.time()) + ttl if ttl else None,
        }
        events = [
            f"Pause recovery for {target} ({duration or 'until ended'}), affected CTs {', '.join(ids) or 'none'}"
        ]
        if detach:
            if not uuid or ttl:
                raise ValueError(
                    "Detach requires a disk and an explicit maintenance end"
                )
            root, targets = verify_targets(record, s)
            running = []
            for ct in ids:
                cfg = host.config(ct)
                state = host.runtime(ct)[0]
                if (
                    cfg.get("lock")
                    or cfg["pending"]
                    or state not in ("running", "stopped")
                ):
                    raise ValueError(f"CT {ct} is not ready for maintenance")
                if state == "running":
                    check_sources(ct, cfg, s)
                    running.append(ct)
            record.update(
                running=running,
                bindings={ct: host.config(ct)["binds"] for ct in running},
            )
            events.extend(
                [
                    f"Open files detected: {busy(root)}",
                    f"Gracefully stop CTs {running}, check open files, sync and unmount {sorted(targets)}",
                ]
            )
        if apply:
            write(record)
            if detach:
                detach_drive(record, s)
                events.append(
                    "Configured volume unmounted. Check any other partitions before unplugging."
                )
        return events
