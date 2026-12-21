"""Explicit operations. Configuration and scheduled remediation have separate lifecycles."""

import os
from pathlib import Path

from . import access, host, maintenance, recovery, report, settings

SYSTEM = Path("/etc/systemd/system")
LINK = Path("/usr/local/bin/homelab")


def system(*args):
    return host.run("systemctl", *args, timeout=120)


def enabled(name):
    return host.run("systemctl", "is-enabled", name, check=False) in (
        "enabled",
        "enabled-runtime",
    )


def toggle(s, enable, apply):
    if not enable:
        if apply:
            system("disable", "--now", recovery.TIMER)
        return ["Disable v2 recovery timer"]
    if not s["recovery"]["uuids"]:
        raise ValueError("Select recovery.uuids in /etc/homelab/recovery.conf first")
    if (
        enabled(recovery.OLD)
        or host.run("systemctl", "is-active", recovery.OLD, check=False) == "active"
    ):
        raise ValueError(
            "Existing DATA1 timer active. Validate v2 in preview, then stop and disable v1 before enabling v2."
        )
    interval = s["recovery"]["interval"]
    if apply:
        if not LINK.is_symlink() or LINK.resolve() != settings.ROOT / "bin/homelab":
            raise ValueError("Install this version before enabling its timer")
        for unit in ("homelab-recovery.service", recovery.TIMER):
            src = settings.ROOT / "systemd" / unit
            dest = SYSTEM / unit
            if dest.exists() and "# Managed by homelab-cli" not in dest.read_text():
                raise ValueError(f"Unmanaged unit {dest}")
            temp = dest.with_suffix(dest.suffix + ".new")
            temp.write_text(src.read_text().replace("@INTERVAL@", str(interval)))
            os.replace(temp, dest)
        system("daemon-reload")
        system("enable", recovery.TIMER)
        system("restart", recovery.TIMER)
        if (
            not enabled(recovery.TIMER)
            or system("is-active", recovery.TIMER) != "active"
        ):
            raise RuntimeError("Timer activation failed")
    return [
        f"Enable recovery every {interval}s for " + ", ".join(s["recovery"]["uuids"])
    ]


def fix(ct, s, apply, path=None):
    if maintenance.affected(ct, s):
        raise ValueError("Target in maintenance")
    view = report.inspect(ct, s, False, path)
    if view["lock"] or view["pending"] or not view["pid"]:
        raise ValueError("Container stopped, locked or pending changes")
    changes = access.changes(view["permissions"], view["mounts"])
    events = [] if path else recovery.execute(s, False, ct)
    if apply:
        events = [] if path else recovery.execute(s, True, ct)
        if any(line.startswith(("Failed", "Deferred", "Reboot")) for line in events):
            return events + ["Inspect again before any ACL grant"]
        with recovery.lock():
            if maintenance.affected(ct, s):
                raise ValueError("Target in maintenance")
            now = report.inspect(ct, s, False, path)
            if (
                now["lock"]
                or now["pending"]
                or now["pid"] != view["pid"]
                or changes != access.changes(now["permissions"], now["mounts"])
            ):
                raise RuntimeError("Plan changed")
            for src, uid in changes:
                access.grant(src, uid)
    events.extend(
        f"{'Verified' if apply else 'Would grant'} directory + default ACL {path} UID {uid}"
        for path, uid in changes
    )
    events.extend(f"Review {x}" for x in view["issues"] if not x.endswith(" grant"))
    if not changes and not view["issues"]:
        events.append("No ACL changes required for configured write scopes")
    return events or ["No actionable changes"]


def update(apply):
    def git(*args):
        return host.run("git", "-C", str(settings.ROOT), *args, timeout=100)

    if git("status", "--porcelain"):
        raise ValueError("Local changes present. Update requires a clean checkout.")
    rev = git("rev-parse", "HEAD")
    if git("branch", "--show-current") != "master":
        raise ValueError("Switch to master first")
    new = git("ls-remote", "--exit-code", "origin", "refs/heads/master").split()[0]
    if rev == new:
        return ["Already current " + rev[:10]]
    if apply:
        git("fetch", "origin", "master")
        if git("rev-parse", "FETCH_HEAD") != new:
            raise ValueError("Remote changed, preview again")
        git("merge", "--ff-only", new)
        host.run(str(settings.ROOT / "bin/homelab"), "version")
        if enabled(recovery.TIMER):
            toggle(settings.load(), True, True)
    return [f"Fast-forward {rev[:10]} to {new[:10]}"]


def history():
    return host.run(
        "journalctl",
        "--no-pager",
        "-o",
        "short-iso",
        "-n",
        "60",
        "_SYSTEMD_UNIT=homelab-recovery.service",
        "+",
        "_SYSTEMD_UNIT=data1-mount-retry.service",
        "+",
        "SYSLOG_IDENTIFIER=homelab-cli",
    ).splitlines()
