"""v2 interface shared by interactive sessions and the recovery timer."""

import argparse
import json
import os
import sqlite3
import sys
import syslog
from pathlib import Path

from . import access, host, incidents, manage, operations, recovery, report, settings


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        self.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS)
        self.add_argument("-y", "--yes", action="store_true", default=argparse.SUPPRESS)
        self.add_argument("--no-color", action="store_true", default=argparse.SUPPRESS)


def parse():
    p = Parser(
        prog="homelab",
        description="Proxmox inventory, access and recovery",
        epilog="Advanced commands: container list | container setup-console | mount list | acl inspect | acl grant | service urls | storage status | version",
    )
    p.set_defaults(json=False, dry_run=False, yes=False)
    commands = p.add_subparsers(dest="command")
    for name, desc in [
        ("dashboard", "Host, drives, containers and timer"),
        ("doctor", "Host checks and service diagnostics"),
        ("inspect", "Inspect one LXC, mounts, accounts and access"),
        ("fix", "Preview and repair approved mounts and directory ACLs"),
        ("services", "Configured service URLs and TCP availability"),
        ("storage", "Storage inventory and recovery"),
        ("recovery", "Manage the recovery timer"),
        ("logs", "Recovery and repair history"),
        ("init", "Discover storage and import existing settings"),
        ("config", "Display or check settings"),
        ("update", "Fast-forward an installed clean checkout"),
    ]:
        sub = commands.add_parser(name, help=desc, description=desc)
        if name in ("inspect", "fix"):
            sub.add_argument("ctid")
            sub.add_argument(
                "--path", help="Check one guest directory within an approved bind"
            )
        if name == "inspect":
            sub.add_argument(
                "--units",
                action="store_true",
                help="Show running systemd service accounts for configuration",
            )
        if name == "init":
            sub.add_argument("--from-config", type=Path)
        if name in ("config", "storage", "recovery"):
            actions = {
                "config": ["show", "check", "discover", "edit"],
                "storage": ["list", "repair"],
                "recovery": ["status", "enable", "disable", "run", "history"],
            }[name]
            sub.add_argument("action", choices=actions, nargs="?", default=actions[0])
        if name == "config":
            sub.add_argument(
                "section", nargs="?", choices=["storage", "services", "recovery"]
            )
    operations.extend(commands)
    args = p.parse_args()
    if args.command == "config" and (args.action == "edit") != bool(args.section):
        p.error("Use homelab config edit {storage,services,recovery}")
    return args


def main():
    a = parse()
    kind = a.command or "dashboard"
    action = getattr(a, "action", None)

    def emit(data):
        if a.json:
            print(json.dumps(data, indent=2))
        elif kind in operations.COMMANDS:
            operations.display(a, data)
        else:
            report.display(kind, data)

    def change(operation):
        if a.dry_run or not a.yes:
            preview = operation(False)
            if a.dry_run:
                return preview
            if not sys.stdin.isatty():
                raise ValueError("Use --dry-run for preview or --yes to apply")
            print(json.dumps(preview, indent=2), file=sys.stderr)
            print("Apply these changes? [y/N] ", end="", file=sys.stderr, flush=True)
            if input().lower() not in ("y", "yes"):
                return ["Cancelled"]
            if preview != operation(False):
                raise RuntimeError("Plan changed. Preview again.")
        if os.geteuid():
            raise PermissionError("Run as root to apply changes")
        result = operation(True)
        if kind != "recovery" or action != "run" or not os.environ.get("INVOCATION_ID"):
            syslog.openlog("homelab-cli")
            syslog.syslog(
                str(kind)
                + " "
                + str(action or "")
                + " "
                + ("settings initialized" if kind == "init" else str(result)[:1500])
            )
        return result

    if kind == "init":
        src = a.from_config or settings.BASE / "homelab.conf"
        if a.from_config is None and not src.exists():
            src = settings.ROOT / "config/homelab.conf"
        if not src.is_absolute():
            src = Path(os.environ.get("HOMELAB_CALLER", ".")) / src
        if settings.BASE.exists() and all(
            (settings.BASE / (k + ".conf")).exists()
            for k in ("services", "recovery", "storage")
        ):
            emit(
                ["Already initialized. Use homelab config discover to compare storage."]
            )
            return 0

        proposed = settings.generate(src)

        def init(apply):
            if apply:
                settings.initialize(src, proposed)
            return proposed

        data = change(init)
    elif kind == "config" and action == "edit":
        if not sys.stdin.isatty() or os.geteuid():
            raise ValueError("Use an interactive root terminal")
        emit(settings.edit(a.section, a.dry_run, a.yes))
        return 0
    elif kind == "update":
        data = change(manage.update)
    elif kind == "logs" or (kind == "recovery" and action == "history"):
        data = manage.history()
    elif kind == "config" and action == "discover":
        data = host.discover()
    elif kind == "recovery" and action == "disable":
        data = change(lambda apply: manage.toggle(None, False, apply))
    else:
        if not (settings.BASE / "storage.conf").exists():
            raise ValueError("Run homelab init first")
        s = settings.load()
        if kind in operations.COMMANDS:
            data = operations.run(a, s, change)
        elif kind == "config":
            data = ["Configuration valid"] if action == "check" else s
        elif kind == "recovery" and action == "status":
            data = {**recovery.status(), **s["recovery"]}
        elif kind == "recovery" and action == "enable":
            data = change(lambda apply: manage.toggle(s, True, apply))
        elif action in ("run", "repair"):

            def run_recovery(apply):
                events = recovery.execute(s, apply)
                if apply:
                    try:
                        events.extend(incidents.collect(s, events))
                    except Exception as err:  # noqa: BLE001 - isolate optional monitoring
                        # Alerting/history failures must not block mount recovery.
                        events.append(f"Monitoring unavailable ({type(err).__name__})")
                return events

            data = change(run_recovery)
        elif kind == "fix":
            data = change(lambda apply: manage.fix(a.ctid, s, apply, a.path))
        elif kind == "inspect":
            data = report.inspect(a.ctid, s, path=a.path)
            if a.units:
                data["discovered"] = access.candidates(a.ctid)
        elif kind == "storage":
            data = host.storage(s["storage"], usage=True)
        elif kind == "doctor":
            data = report.doctor(s)
        elif kind == "services":
            data = report.services(s)
        else:
            data = report.dashboard(s)
    emit(data)
    return int(
        isinstance(data, list) and any(str(x).startswith("Failed") for x in data)
    )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (
        *host.ERRORS,
        sqlite3.Error,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        EOFError,
    ) as e:
        if "--json" in sys.argv:
            print(json.dumps({"error": str(e)}))
        else:
            print(f"homelab: {e}", file=sys.stderr)
        sys.exit(1)
