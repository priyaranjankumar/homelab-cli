#!/usr/bin/env bash
# Read-only CLI checks for an initialized Proxmox host.
set -euo pipefail
cli=$(cd "$(dirname "$0")/.." && pwd)/bin/homelab
check_json() {
    echo "Checking $*"
    "$cli" --json "$@" | python3 -c 'import json,sys; data=json.load(sys.stdin); assert isinstance(data,(list,dict)) and "error" not in data'
}
check_json version
check_json config check
check_json dashboard
check_json doctor
check_json services
check_json storage
check_json storage status
check_json storage repair --dry-run
check_json container list
check_json mount list
check_json service urls
check_json recovery status
check_json recovery run --dry-run
check_json logs
check_json disk health
check_json disk usage
check_json incidents
check_json maintenance status
check_json notify status
check_json backup audit
for id in "$@"; do
    check_json inspect "$id"
    check_json fix "$id" --dry-run
done
echo "Checking human-readable output"
"$cli" >/dev/null
"$cli" storage >/dev/null
"$cli" storage repair --dry-run >/dev/null
"$cli" recovery status >/dev/null
"$cli" recovery history >/dev/null
"$cli" config check >/dev/null
"$cli" services >/dev/null
"$cli" doctor >/dev/null
