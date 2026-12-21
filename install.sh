#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")" && pwd)
link=/usr/local/bin/homelab
completion=/etc/bash_completion.d/homelab
case "${1:-}" in
    --help|-h) echo "Usage: sudo ./install.sh [--uninstall]"; exit ;;
    --uninstall|-u|"") ;;
    *) echo "Unknown option" >&2; exit 2 ;;
esac
(( EUID == 0 )) || { echo "Run as root" >&2; exit 1; }
if [[ -n "${1:-}" ]]; then
    [[ -L "$link" && $(readlink -f "$link") == "$root/bin/homelab" ]] || { echo "Not this installation" >&2; exit 1; }
    if [[ -f /etc/systemd/system/homelab-recovery.timer ]]; then
        "$link" recovery disable --yes
        for unit in homelab-recovery.timer homelab-recovery.service; do
            path=/etc/systemd/system/$unit
            if grep -q '^# Managed by homelab-cli' "$path"; then unlink "$path"; fi
        done
        systemctl daemon-reload
    fi
    if [[ -L "$completion" && $(readlink -f "$completion") == "$root/completions/homelab" ]]; then unlink "$completion"; fi
    unlink "$link"
    echo "Configuration retained at /etc/homelab"
    exit
fi
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3,11))' || { echo "Python 3.11+ required" >&2; exit 1; }
for bin in pct lxc-info systemctl getfacl setfacl; do command -v "$bin" >/dev/null; done
if [[ -e "$link" && ! -L "$link" ]]; then echo "Refusing to overwrite $link" >&2; exit 1; fi
if [[ ! -f /etc/homelab/storage.conf ]]; then
    args=()
    if [[ -L "$link" ]]; then
        prev=$(dirname "$(dirname "$(readlink -f "$link")")")/config/homelab.conf
        if [[ -f "$prev" ]]; then args=(--from-config "$prev"); fi
    fi
    "$root/bin/homelab" init "${args[@]}" --yes >/dev/null
fi
"$root/bin/homelab" config check
if [[ -d /etc/bash_completion.d && ( ! -e "$completion" || -L "$completion" ) ]]; then
    ln -sfn "$root/completions/homelab" "$completion"
fi
ln -s "$root/bin/homelab" "$link.new.$$"
mv -T "$link.new.$$" "$link"
"$link" version
echo "Installed. Review homelab config before enabling recovery."
