#!/usr/bin/env bash
set -euo pipefail
HOMELAB_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
source "$HOMELAB_ROOT/lib/common.sh"
source "$HOMELAB_ROOT/lib/acl.sh"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p "$tmp/tree/child" "$tmp/tree/lost+found" "$tmp/out"
ln -s "$tmp/out" "$tmp/tree/link"
touch "$tmp/tree/sample"
printf '0 100000 1000\n1000 300000 100\n' > "$tmp/map"
[[ $(_acl_map_uid 0 "$tmp/map") == 100000 ]]
[[ $(_acl_map_uid 1005 "$tmp/map") == 300005 ]]
! _acl_map_uid 1100 "$tmp/map" || exit 1
[[ $(_acl_expand_mounts "$tmp/tree|/test") == "$tmp/tree|/test|parent|" ]]
[[ $(HOMELAB_SCAN_LINKS=true _acl_expand_mounts "$tmp/tree|/test") == *'|symlink|'* ]]
HOMELAB_DIRS_ONLY=true _acl_apply_tree "$tmp/tree" 100000
for p in "$tmp/tree" "$tmp/tree/child"; do
    [[ $(_acl_check_access "$p" 100000) == rwx ]]
    [[ $(_acl_check_access "$p" 100000 default) == rwx ]]
done
for p in "$tmp/out" "$tmp/tree/lost+found" "$tmp/tree/sample"; do
    [[ $(_acl_check_access "$p" 100000) == None ]]
done
setfacl -m m::r-x "$tmp/tree"
[[ $(_acl_check_access "$tmp/tree" 100000) == r-x ]]
[[ $(_acl_check_access "$tmp/tree" 100000 default) == rwx ]]
_acl_apply_tree "$tmp/tree" 100000
[[ $(_acl_check_access "$tmp/tree/sample" 100000) == rw- ]]
echo "ACL tests passed"
# No magic UID fallback if the service is absent.
pct() { return 1; }
if _acl_detect_service_users 122 "hostname: quantum" 2>/dev/null; then exit 1; fi
pct() { printf '%s\n' 'root:0' 'root:0' 'worker:999'; }
[[ $(_acl_detect_service_users 122 "hostname: quantum") == $'root:0\nworker:999' ]]
echo "Service identity tests passed"
mkdir "$tmp/owned"
chmod 0500 "$tmp/owned"
_acl_apply_tree "$tmp/owned" "$(id -u)"
[[ $(_acl_check_access "$tmp/owned" "$(id -u)") == rwx ]]
[[ $(_acl_check_access "$tmp/owned" "$(id -u)" default) == rwx ]]
[[ $(_acl_parse_bind_mounts $'mp0: /srv/data,mp=/data\nmp1: local-lvm:disk,mp=/disk') == '/srv/data|/data' ]]
echo "Ownership and bind parsing tests passed"
