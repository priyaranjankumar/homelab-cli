# homelab CLI 2.0

Manage storage and LXC services on a Proxmox VE node. The dashboard shows disk health, guest mounts and scheduled recovery. Diagnostics are read-only. The repair commands show a plan and ask before applying it.

## Daily use

| Command | Purpose |
| --- | --- |
| `homelab` | View the host dashboard |
| `homelab doctor` | Check host tools, storage, running containers, service ports and directory ACLs |
| `homelab inspect 200` | Trace an LXC from its host disks to guest mounts and service identities |
| `homelab inspect 200 --units` | Discover running systemd units and filesystem UIDs |
| `homelab inspect 200 --path /data/shared` | Check a specific directory without walking the entire disk |
| `homelab fix 200 --dry-run` | Preview recovery and scoped directory permission repairs |
| `homelab fix 200 --path /data/shared` | Repair only that directory and its default ACL, after confirmation |
| `homelab storage` | View all configured mount sources, UUIDs, free space and health |
| `homelab services` | List containers, configured URLs and TCP reachability |
| `homelab recovery` | Show timer state, managed disks, interval and cooldown |
| `homelab logs` | Read recent recovery and manual action logs |
| `homelab config` | Display v2 settings |
| `homelab update --dry-run` | Compare the current clean master checkout to its Git origin |

Use `--json` for scripts, `--no-color` for plain output and `--help` for options. `--dry-run` takes priority over `--yes`. Without an interactive terminal, use one of those flags for operations that make changes.

## Install or upgrade

Run as root on a Proxmox VE node with Python 3.11+, Bash, systemd, LXC tools, Git and the Debian `acl` package. No pip dependencies. Keep the checkout root-owned and outside guest shares, since systemd runs this code as root.

```bash
git clone https://github.com/priyaranjankumar/homelab-cli.git /opt/homelab-cli
cd /opt/homelab-cli
./install.sh
homelab config check
homelab doctor
```

The installer creates missing settings, preserves the previous CLI checkout and existing settings, switches the CLI symlink, and installs Bash completion when available. Start a new shell to load completion. Recovery is opt-in. To preview a migration before installation, run the following from the new checkout.

```bash
./bin/homelab init --from-config /absolute/path/to/old/config/homelab.conf --dry-run
```

Use only trusted root-owned legacy configuration. Legacy shell commands source that file. A fresh installation uses generic defaults. If upgrading from a symlink installation, the installer imports the previous configuration automatically. `init` never overwrites existing settings.

## Configuration

The host stores private settings under `/etc/homelab`. Keep this directory out of Git. The three v2 files contain JSON. After editing, run `homelab config check`.
Use `homelab config edit services`, `homelab config edit storage` or `homelab config edit recovery` to validate changes before saving them. The editor comes from VISUAL or EDITOR. Discovery uses matching unit names and lists possible accounts for unmatched bind mounts. Review these with `homelab inspect 200 --units` before adding any write scopes.

| File | Contents |
| --- | --- |
| `homelab.conf` | Legacy Bash settings for compatibility commands |
| `storage.conf` | Host mount paths mapped to UUID, filesystem type and root within the filesystem |
| `services.conf` | Container names, ports and service account policies |
| `recovery.conf` | Approved UUIDs, timer interval and per-container cooldown in seconds |

`homelab config discover` lists currently mounted ext4 and XFS block storage under /srv and /mnt. Review and merge additions into storage.conf. A missing drive cannot be discovered until connected. One UUID can have multiple bind paths. The dashboard counts each disk once. Container dependencies are read from local Proxmox configurations at runtime, including mp entries and explicit lxc.mount.entry binds. Snapshot sections are ignored.

### Multiple services and users

Use `homelab inspect 200 --units` to find the service names. For example, a frontend might need one guest directory, while a worker needs two. A second worker might use another Unix account in the same unit.

```json
{
  "200": {
    "name": "files",
    "scheme": "https",
    "port": 8443,
    "accounts": [
      {"unit": "frontend", "write": ["/incoming"]},
      {"unit": "processor", "user": "worker", "write": ["/incoming", "/library"]},
      {"unit": "processor", "user": "indexer", "write": ["/index"]},
      {"user": "1005"}
    ]
  }
}
```

- Each rule resolves the running service's filesystem UID or the explicit account inside that LXC. Host UIDs come from its live UID map, including split ranges. No guessed UID or blanket grant for root.
- A service with multiple observed UIDs in its cgroup needs explicit user selection before v2 proposes a grant. Unit checks require systemd. For other supervisors, supply a guest username or numeric UID. For nested Docker workloads, use the identity as seen by the LXC.
- Rules without a write list are observational. Each write entry must match a guest bind root. A path-specific repair can target a child within that root, but cannot cross an unapproved nested mount or follow symlinks. No ordinary operation scans the entire tree.
- Shared UIDs on one filesystem share the same permissions. Distinct service names cannot isolate accounts mapped to the same host UID. Use distinct mappings for isolation.
- Reports show owner or named ACL entries after applying masks. Group access and process capabilities may also allow access. Default ACLs are subject to creation modes. Existing files moved into a directory keep their ACLs.
- `fix` targets directory access and inheritance. It skips read-only mounts, unverified sources, ambiguous users and restrictive ACL masks. Review anything marked for manual attention. After a reboot run inspection again before changing ACLs.
- URL checks use static net0 IPv4 and a configured port. A reachable TCP port alone does not guarantee application health.

### Automatic storage recovery

Review storage.conf first. Set recovery.conf to one or more actual filesystem UUIDs listed by `homelab storage`. The initial list is empty.

```json
{
  "uuids": ["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"],
  "interval": 300,
  "cooldown": 1800
}
```

```bash
homelab config check
homelab recovery run --dry-run
homelab recovery enable
homelab recovery status
homelab recovery history
```

Only enable a single scheduler. If an earlier data1-mount-retry timer is active, validate the preview first and stop the old timer before enabling this one. Re-run enable after changing the interval. `homelab recovery disable` stops scheduling without unmounting storage or deleting settings.

The timer runs `homelab recovery run --yes`. It verifies device identity, starts missing existing systemd mount units for approved disks, checks host binds and compares guest mount tables. It rechecks each affected running LXC before requesting a graceful reboot and verifies mounts and configured systemd services afterwards. The current disk generation and per-container cooldown limit retries. Stopped, locked, pending-change and healthy guests are left alone. Missing drives, read-only host mounts, unknown source units and mismatched host storage require a later retry or operator attention.

Recovery never formats, forcibly unmounts, edits fstab, rewrites container configuration, or changes ACLs. It cannot repair a faulty USB connection. A reboot interrupts services in that LXC. `homelab storage repair` runs the same policy manually. Logs are in the system journal under homelab-recovery.service.

## Compatibility and maintenance

The advanced commands remain available.

```bash
homelab container list
homelab mount list
homelab storage status
homelab service urls
homelab acl inspect 200
homelab acl inspect 200 --scan-links
homelab acl grant 200 --directories-only --dry-run
homelab container setup-console 200 --dry-run
```

Legacy ACL inspection uses the service map in homelab.conf. Legacy grants also check v2 write scopes when configured. They can recursively change existing files and propose container mount entries. Use `fix` for routine repairs. The optional symlink scan can take several minutes. Console setup changes root autologin and the MOTD.

`homelab update` requires a clean Git checkout on master and a trusted origin. It displays the proposed fast-forward and preserves host settings. `./uninstall.sh` disables managed recovery and removes installer links and managed units, keeping private settings intact. To roll back, restore the previous CLI symlink and re-enable the previous timer only after disabling the new one.

## Tests

```bash
python3 -m unittest discover -s tests
bash tests/acl.sh
bash tests/smoke.sh 200
```

The Python suite simulates storage failures and user mappings. The Bash ACL tests use disposable directories on a filesystem supporting numeric ACLs. The smoke suite uses read-only commands and previews on an initialized Proxmox host. Replace 200 with a running CT ID.
