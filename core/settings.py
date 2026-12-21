"""Keep site settings and secrets outside the checkout."""

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from . import access, host

BASE = Path("/etc/homelab")
ROOT = Path(__file__).resolve().parents[1]


def legacy(path):
    values = {}
    for line in path.read_text().splitlines():
        if not re.match(r"^(ACL_UNITS|ACL_USERS|SERVICE_NAMES|SERVICE_PORTS)=", line):
            continue
        key, _, val = line.partition("=")
        words = shlex.split(val, comments=True)
        values[key] = dict(x.split(":", 1) for x in " ".join(words).split() if ":" in x)
    return values


def generate(path):
    old = legacy(path)
    services = {}
    for ct in host.ids():
        cfg = host.config(ct)
        units = old.get("ACL_UNITS", {}).get(ct, "")
        users = old.get("ACL_USERS", {}).get(ct, "")
        port = old.get("SERVICE_PORTS", {}).get(ct, "")
        svc = {"name": old.get("SERVICE_NAMES", {}).get(ct, cfg.get("hostname", ct))}
        if port.isdecimal():
            svc["port"] = int(port)
        rules = []
        if users:
            rules = [{"user": x} for x in users.split(",")]
        elif units:
            rules = [{"unit": x} for x in units.split(",")]
        elif cfg.get("hostname"):
            # Record only exact service matches. Never infer a write policy.
            try:
                discovered = access.candidates(ct)
            except host.ERRORS:
                discovered = []
            names = {cfg["hostname"].lower(), svc["name"].lower()}
            rules = [
                {"unit": r["unit"]} for r in discovered if r["unit"].lower() in names
            ]
            if cfg["binds"] and not rules:
                svc["candidates"] = [
                    {"unit": r["unit"], "uid": r.get("uid")}
                    for r in discovered
                    if not r["unit"].startswith(
                        ("systemd-", "getty", "container-getty", "console-getty")
                    )
                ]
        svc["accounts"] = rules
        services[ct] = svc
    return {
        "storage": host.discover(),
        "services": services,
        "recovery": {"uuids": [], "interval": 300, "cooldown": 1800},
    }


def validate(s):
    if not all(isinstance(s[k], dict) for k in ("services", "storage", "recovery")):
        raise ValueError("Configuration sections must be objects")
    for path, spec in s["storage"].items():
        if (
            not path.startswith("/")
            or path == "/"
            or os.path.normpath(path) != path
            or not spec["root"].startswith("/")
        ):
            raise ValueError("Use absolute mount paths")
        if not re.fullmatch("[0-9a-fA-F-]+", spec["uuid"]) or spec["fs"] not in (
            "ext4",
            "xfs",
        ):
            raise ValueError(f"Invalid device for {path}")
    r = s["recovery"]
    if (
        not isinstance(r["uuids"], list)
        or not isinstance(r["interval"], int)
        or not isinstance(r["cooldown"], int)
    ):
        raise TypeError("Expected UUID list and integer interval and cooldown")
    if not (60 <= r["interval"] <= 86400 and 60 <= r["cooldown"] <= 86400):
        raise ValueError("Use 60–86400 seconds")
    if not set(r["uuids"]) <= {
        v["uuid"] for v in s["storage"].values() if v["root"] == "/"
    }:
        raise ValueError("Recovery UUID must have a configured disk root")
    for ct, svc in s["services"].items():
        if not ct.isdecimal():
            raise ValueError("Invalid container ID")
        if svc.get("scheme", "http") not in ("http", "https"):
            raise ValueError("Invalid URL scheme")
        if "port" in svc and not (1 <= svc["port"] <= 65535):
            raise ValueError("Invalid port")
        for rule in svc.get("accounts", []):
            if not (rule.get("unit") or "user" in rule):
                raise ValueError("Missing unit or user")
            for key in ("unit", "user"):
                if key in rule and not re.fullmatch(
                    r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*", str(rule[key])
                ):
                    raise ValueError("Invalid unit or user")
            if not isinstance(rule.get("write", []), list) or any(
                not p.startswith("/") for p in rule.get("write", [])
            ):
                raise ValueError("write must list guest mount paths")
    return s


def load():
    return validate(
        {
            k: json.loads((BASE / (k + ".conf")).read_text())
            for k in ("storage", "services", "recovery")
        }
    )


def initialize(path, settings):
    validate(settings)
    BASE.mkdir(mode=0o700, parents=True, exist_ok=True)
    for key, value in [("homelab", path.read_text())] + [
        (k, json.dumps(v, indent=2) + "\n") for k, v in settings.items()
    ]:
        target = BASE / (key + ".conf")
        if not target.exists():
            with target.open("x") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(value)


def edit(section, dry, yes):
    """Validate the complete proposal before atomically replacing a single file."""
    target = BASE / (section + ".conf")
    original = target.read_bytes()
    with tempfile.TemporaryDirectory(dir=BASE) as tmp:
        proposal = Path(tmp) / target.name
        proposal.write_bytes(original)
        editor = shlex.split(
            os.environ.get("VISUAL") or os.environ.get("EDITOR") or "editor"
        )
        subprocess.run([*editor, str(proposal)], check=True)
        content = proposal.read_bytes()
        if content == original:
            return ["No changes"]
        parsed = json.loads(content)
        validate({**load(), section: parsed})
        if dry:
            return ["Valid changes. Dry run left settings untouched."]
        if not yes:
            print(
                f"Save changes to {target}? [y/N] ", file=sys.stderr, end="", flush=True
            )
            if input().lower() not in ("y", "yes"):
                return ["Cancelled"]
        if target.read_bytes() != original:
            raise RuntimeError("File changed during editing")
        proposal.chmod(0o600)
        os.replace(proposal, target)
    return [
        "Configuration saved. Run homelab recovery enable to refresh the timer if you changed its interval."
    ]
