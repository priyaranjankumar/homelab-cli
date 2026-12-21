"""Read host and guest mount namespaces without accessing stale filesystem paths."""

import os
import posixpath
import re
import stat
import subprocess
from pathlib import Path
from typing import NamedTuple

PVE = Path("/etc/pve/lxc")
PROC = Path("/proc")
UUID_DIR = Path("/dev/disk/by-uuid")
ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


def run(*args, timeout=15, check=True):
    p = subprocess.run(
        args,
        text=True,
        capture_output=True,
        check=False,
        timeout=timeout,
        env={**os.environ, "LC_ALL": "C"},
    )
    if check and p.returncode:
        raise RuntimeError(
            f"{args[0]} failed ({p.returncode}) {p.stderr.strip()[:250]}"
        )
    return p.stdout.strip()


def unescape(s):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), s)


class Mount(NamedTuple):
    device: str
    root: str
    fs: str
    opts: set
    flags: set
    mid: str
    parent: str


def parse_mounts(lines):
    groups = {}
    for line in lines:
        pre, post = line.split(" - ", 1)
        mid, parent, dev, root, dest, flags, *_ = pre.split()
        fs, _, opts, *_ = post.split()
        groups.setdefault(unescape(dest), []).append(
            Mount(
                dev,
                unescape(root),
                fs,
                set(opts.split(",")),
                set(flags.split(",")),
                mid,
                parent,
            )
        )
    result = {}
    for dest, rows in groups.items():
        parents = {m.parent for m in rows}
        top = [m for m in rows if m.mid not in parents]
        if len(top) == 1:
            result[dest] = top[0]
        else:
            result[dest] = None  # never treat ambiguous stacks as missing
    return result


def namespace(pid="self"):
    return parse_mounts(
        (PROC / str(pid) / "mountinfo").read_text(errors="surrogateescape").splitlines()
    )


def device(uuid):
    try:
        st = (UUID_DIR / uuid).stat()
    except FileNotFoundError:
        return None
    if stat.S_ISBLK(st.st_mode):
        return f"{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}"


def under(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def closest(path, roots):
    return max((p for p in roots if under(path, p)), key=len, default=None)


def mount_status(m, dev, root, fs, host=False):
    if not m:
        return "missing"
    if "shutdown" in m.opts:
        return "shutdown"
    if (m.device, m.root, m.fs) != (dev, root, fs):
        return "wrong source"
    if "ro" in m.opts or (host and "ro" in m.flags):
        return "read-only"
    return "ok"


def discover():
    table = namespace()
    uuids = {device(p.name): p.name for p in UUID_DIR.iterdir()}
    roots = {}
    for path, m in table.items():
        if not m or m.device not in uuids or m.fs not in ("ext4", "xfs"):
            continue
        if not (path.startswith(("/srv/", "/mnt/"))):
            continue
        roots[path] = {"uuid": uuids[m.device], "root": m.root, "fs": m.fs}
    return roots


def storage(roots, usage=False):
    table = namespace()
    rows = {}
    for path, spec in roots.items():
        m = table.get(path)
        dev = device(spec["uuid"])
        state = (
            mount_status(m, dev, spec["root"], spec["fs"], True) if dev else "offline"
        )
        if path in table and not m:
            state = "ambiguous"
        row = dict(**spec, device=dev, state=state, mount_id=m.mid if m else None)
        if usage and state == "ok":
            v = os.statvfs(path)
            row.update(
                size_gib=round(v.f_blocks * v.f_frsize / 2**30, 1),
                free_gib=round(v.f_bavail * v.f_frsize / 2**30, 1),
            )
        rows[path] = row
    return rows


def parse_config(text):
    data = {"binds": {}, "readonly": [], "pending": "[PENDING]" in text}
    for line in text.splitlines():
        if line.startswith("["):
            break
        key, _, v = line.partition(":")
        v = v.strip()
        if key in ("hostname", "lock", "memory", "cores", "net0", "onboot"):
            data[key] = v
        if re.fullmatch("mp[0-9]+", key):
            src, *opts = v.split(",")
            src = src.removeprefix("volume=")
            dst = next((x[3:] for x in opts if x.startswith("mp=")), "")
        elif key == "lxc.mount.entry":
            fields = v.split()
            if len(fields) < 4:
                continue
            src, dst = fields[:2]
            opts = fields[3].split(",")
            if not {"bind", "rbind"}.intersection(opts):
                continue
        else:
            continue
        if not (dst and src.startswith("/")):
            continue
        dst = posixpath.normpath("/" + unescape(dst).lstrip("/"))
        if dst in data["binds"]:
            raise ValueError(f"duplicate target {dst}")
        data["binds"][dst] = posixpath.normpath(unescape(src))
        if "ro" in opts or "ro=1" in opts:
            data["readonly"].append(dst)
    return data


def ids():
    return sorted([p.stem for p in PVE.glob("*.conf") if p.stem.isdecimal()], key=int)


def config(ct):
    if not re.fullmatch("[1-9][0-9]+", ct):
        raise ValueError("Invalid LXC ID")
    return parse_config((PVE / (ct + ".conf")).read_text())


def runtime(ct):
    out = run("lxc-info", "-n", ct, "-s", "-p")
    attrs = dict(line.split(":", 1) for line in out.splitlines() if ":" in line)
    state = attrs["State"].strip().lower()
    return state, attrs["PID"].strip() if state == "running" else None


def dependencies(cfg, volumes):
    result = {}
    for dest, src in cfg["binds"].items():
        base = closest(src, volumes)
        if not base:
            continue
        vol = volumes[base]
        suffix = src[len(base) :].strip("/")
        result[dest] = {
            "source": src,
            "base": base,
            "uuid": vol["uuid"],
            "root": posixpath.join(vol["root"], suffix) if suffix else vol["root"],
        }
    return result


def inspect_mounts(cfg, volumes, pid):
    guest = namespace(pid) if pid else {}
    result = dependencies(cfg, volumes)
    for dest, row in result.items():
        vol = volumes[row["base"]]
        m = guest.get(dest)
        if vol["state"] != "ok":
            state = "host " + vol["state"]
        elif not pid:
            state = "inactive"
        elif dest in guest and not m:
            state = "ambiguous"
        else:
            state = mount_status(m, vol["device"], row["root"], vol["fs"])
        row.update(
            state=state, readonly=dest in cfg["readonly"] or bool(m and "ro" in m.flags)
        )
    for dest, src in cfg["binds"].items():
        if dest not in result:
            result[dest] = {"source": src, "state": "unmanaged", "readonly": True}
    return result


def select_directory(path, binds, pid):
    """Resolve an optional child only within its nearest verified bind."""
    base = closest(path, binds)
    if (
        not base
        or not path.startswith("/")
        or posixpath.normpath(path) != path
        or "lost+found" in Path(path).parts
        or not pid
    ):
        raise ValueError("Choose a normal absolute path under a running container bind")
    row = binds[base]
    if row["state"] != "ok":
        raise ValueError(f"{base} is {row['state']}")
    source = posixpath.join(row["source"], posixpath.relpath(path, base))
    source = posixpath.normpath(source)
    if os.path.realpath(source) != source or not os.path.isdir(source):
        raise ValueError("Missing directory or symlink in requested path")
    if (
        closest(source, namespace()) != row["base"]
        or closest(path, namespace(pid)) != base
    ):
        raise ValueError("Unverified nested mount")
    if not os.path.samefile(source, PROC / pid / "root" / path.lstrip("/")):
        raise ValueError("Guest and host directories differ")
    return {path: {**row, "source": source, "scope": base}}
