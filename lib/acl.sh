#!/usr/bin/env bash
# homelab-cli/lib/acl.sh — ACL inspection and management for LXC bind mounts
# Sourced by bin/homelab; never executed directly.

# ─── Help ────────────────────────────────────────────────────────────
_acl_usage() {
    cat <<EOF
${C_BOLD}${C_WHITE}homelab acl${C_RESET} — ACL inspection and management

${C_BOLD}USAGE${C_RESET}
    homelab acl <subcommand> <vmid> [options]

${C_BOLD}SUBCOMMANDS${C_RESET}
    ${C_CYAN}inspect${C_RESET} <vmid>   Inspect ACLs for a container's bind mounts
    ${C_CYAN}grant${C_RESET}   <vmid>   Grant recommended ACLs to bind mounts

${C_BOLD}OPTIONS${C_RESET}
    --scan-links  Include recursive symlink discovery (inspect only)
    --directories-only  Grant on directories and inherited ACLs only
    --json        Output in JSON format
    --dry-run     Preview changes without applying them (grant only)
    -h, --help    Show this help message

${C_BOLD}EXAMPLES${C_RESET}
    homelab acl inspect 103
    homelab acl grant 103
    homelab acl grant 103 --dry-run
    homelab --json acl inspect 103

${C_DIM}The inspect subcommand is read-only; only grant modifies the system.${C_RESET}
EOF
}

# ─── Inspect helpers ────────────────────────────────────────────────

_normalize_path() {
    local path="$1"
    local IFS='/'
    local -a parts
    read -ra parts <<< "$path"
    local -a output=()
    for part in "${parts[@]}"; do
        if [[ -z "$part" || "$part" == "." ]]; then
            continue
        fi
        if [[ "$part" == ".." ]]; then
            if (( ${#output[@]} > 0 )); then
                unset "output[$(( ${#output[@]} - 1 ))]"
                output=("${output[@]}")
            fi
        else
            output+=("$part")
        fi
    done
    echo "/${output[*]}"
}

_acl_expand_mounts() {
    local mounts="$1"
    local -A seen
    
    # First pass: mark all explicit parent container paths as seen
    while IFS='|' read -r host_path container_path; do
        [[ -z "$host_path" ]] && continue
        seen["$container_path"]=1
    done <<< "$mounts"
    
    # Second pass: output parents, and find sub-mounts / symlinks
    while IFS='|' read -r host_path container_path; do
        [[ -z "$host_path" ]] && continue
        [[ "$host_path" == /* && "$container_path" == /* && "$container_path" != *"|"* ]] || continue
        echo "${host_path}|${container_path}|parent|"
        
        if [[ -d "$host_path" ]]; then
            # 1. Sub-mounts
            local submounts
            submounts="$(awk -v p="${host_path}/" 'index($5, p) == 1 {print $5}' /proc/self/mountinfo 2>/dev/null || true)"
            while IFS= read -r sm; do
                [[ -z "$sm" || "$sm" == *"|"* ]] && continue
                [[ "$sm" == "$host_path" ]] && continue
                local rel_path="${sm#$host_path/}"
                local container_sm="${container_path}/${rel_path}"
                container_sm="$(echo "$container_sm" | tr -s '/')"
                
                # Only output if not explicitly mounted in config
                if [[ -z "${seen["$container_sm"]:-}" ]]; then
                    echo "${sm}|${container_sm}|submount|"
                    seen["$container_sm"]=1
                fi
            done <<< "$submounts"
            
            # Never traverse media trees during ordinary inspection.
            [[ "${HOMELAB_SCAN_LINKS:-false}" == true ]] || continue
            echo "Scanning links under $host_path ..." >&2
            # 2. Symlinks
            while IFS= read -r -d '' sl; do
                [[ -z "$sl" ]] && continue
                [[ "$sl" != *"|"* && "$sl" != *$'\n'* ]] || continue
                local target_text
                target_text="$(readlink "$sl")" || continue
                [[ "$target_text" != *"|"* && "$target_text" != *$'\n'* ]] || continue
                local resolved_host
                resolved_host="$(readlink -f "$sl")" || continue
                
                [[ "$resolved_host" != *"|"* && "$resolved_host" != *$'\n'* ]] || continue
                [[ -z "$resolved_host" ]] && continue
                [[ ! -e "$resolved_host" ]] && continue
                
                local norm_resolved
                norm_resolved="$(_normalize_path "$resolved_host")"
                local norm_host_path
                norm_host_path="$(_normalize_path "$host_path")"
                
                if [[ "$norm_resolved" != "$norm_host_path"/* && "$norm_resolved" != "$norm_host_path" ]]; then
                    local container_target=""
                    if [[ "$target_text" == /* ]]; then
                        container_target="$target_text"
                    else
                        local sl_dir_host="$(dirname "$sl")"
                        local rel_sl_dir="${sl_dir_host#$host_path}"
                        local container_sl_dir="${container_path}/${rel_sl_dir}"
                        container_target="${container_sl_dir}/${target_text}"
                        container_target="$(_normalize_path "$container_target")"
                    fi
                    
                    if [[ -z "${seen["$container_target"]:-}" ]]; then
                        echo "${norm_resolved}|${container_target}|symlink|${sl}"
                        seen["$container_target"]=1
                    fi
                fi
            done < <(find -P "$host_path" -type l -print0)
        fi
    done <<< "$mounts"
}

# _acl_mount_in_config <vmid> <host_path> <container_path>
#   Check if a mount entry already exists in the Proxmox LXC config.
_acl_mount_in_config() {
    local vmid="$1"
    local host_path="$2"
    local container_path="$3"
    local config_file="/etc/pve/lxc/${vmid}.conf"
    local dest="${container_path#/}"

    [[ ! -f "$config_file" ]] && return 1

    awk -v src="$host_path" -v dst="$dest" '$1=="lxc.mount.entry:" && $2==src && $3==dst {found=1} END {exit !found}' "$config_file"
}

# _acl_add_mount_entry <vmid> <host_path> <container_path>
#   Add a lxc.mount.entry line to the Proxmox LXC config file.
_acl_add_mount_entry() {
    local vmid="$1"
    local host_path="$2"
    local container_path="$3"
    local config_file="/etc/pve/lxc/${vmid}.conf"
    local dest="${container_path#/}"

    local entry="lxc.mount.entry: ${host_path} ${dest} none bind,optional,create=dir 0 0"

    [[ "$host_path" == /* && "$container_path" == /* && -d "$host_path" ]] || return 1
    [[ "$host_path$container_path" != *[[:space:]]* && "$container_path/" != *"/../"* ]] || return 1
    # Already present?
    if _acl_mount_in_config "$vmid" "$host_path" "$container_path"; then
        return 0
    fi

    if echo "$entry" >> "$config_file"; then
        return 0
    else
        return 1
    fi
}

# _acl_get_config <vmid>
#   Retrieve the pct config for a container, or fail.
_acl_get_config() {
    local vmid="$1"
    local config
    if ! config="$(pct config "$vmid" 2>&1)"; then
        log_error "Container ${vmid} not found or not accessible."
        exit 1
    fi
    echo "$config"
}

# _acl_get_hostname <config>
_acl_get_hostname() {
    local config="$1"
    local hostname
    hostname="$(echo "$config" | grep -oP '^hostname:\s*\K\S+' || true)"
    echo "${hostname:-unknown}"
}

# _acl_is_unprivileged <config>
_acl_is_unprivileged() {
    local config="$1"
    echo "$config" | grep -qP '^\s*unprivileged:\s*1'
}

# Prefer the running service's filesystem UID. Never infer access from a
# display name, the first login account or the container's init process.
_acl_detect_service_users() {
    local vmid="$1" config="$2" units overrides info
    overrides="$(map_lookup "${ACL_USERS:-}" "$vmid" || true)"
    units="$(map_lookup "${ACL_UNITS:-}" "$vmid" || true)"
    units="${units:-$(_acl_get_hostname "$config")}"
    if [[ -z "$overrides" && ! "$units" =~ ^[a-zA-Z0-9_.@,-]+$ ]]; then
        log_error "Invalid unit name for CT $vmid"
        return 1
    fi
    if ! info="$(pct exec "$vmid" -- sh -ec '
        IFS=,
        set -f
        for name in ${1:-$2}; do
            if [ -n "$1" ]; then
                case "$name" in
                    *[!0-9]*) uid=$(id -u -- "$name") ;;
                    *) uid=$name ;;
                esac
            else
                pid=$(systemctl show --property=MainPID --value -- "${name%.service}.service")
                [ "$pid" -gt 0 ] || exit 1
                uid=$(awk "/^Uid:/ {print \$5}" "/proc/$pid/status")
            fi
            case "$uid" in ""|*[!0-9]*) exit 1;; esac
            user=$(getent passwd "$uid" | cut -d: -f1)
            printf "%s:%s\n" "${user:-uid$uid}" "$uid"
        done
    ' sh "$overrides" "$units")" || [[ -z "$info" ]]; then
        log_error "Cannot identify the running service for CT $vmid. Set ACL_UNITS or ACL_USERS in config/homelab.conf. No UID assumed."
        return 1
    fi
    local line
    while IFS= read -r line; do
        [[ "$line" =~ ^[a-zA-Z0-9_.@-]+:(0|[1-9][0-9]*)$ ]] || { log_error "Invalid service identity"; return 1; }
    done <<< "$info"
    sort -u <<< "$info"
}

_acl_map_uid() {
    awk -v uid="$1" '$1 <= uid && uid < $1 + $3 { printf "%.0f\n", $2 + uid - $1; found=1; exit }
        END { if (!found) exit 1 }' "$2"
}

# _acl_parse_bind_mounts <config>
#   Parse mp0, mp1, ... lines from the config.
#   Output: one line per mount with format "host_path|container_path"
_acl_parse_bind_mounts() {
    local config="$1"
    # mp lines look like: mp0: /host/path,mp=/container/path[,options...]
    echo "$config" | grep -P '^\s*mp\d+:' | while IFS= read -r line; do
        # Strip key prefix (mp0: )
        local value="${line#*: }"
        # Host path is the first comma-separated field
        local host_path="${value%%,*}"
        # Container path follows mp=
        local container_path
        container_path="$(echo "$value" | grep -oP 'mp=\K[^,]+' || true)"
        if [[ "$host_path" == /* && "$container_path" == /* && "$host_path$container_path" != *"|"* ]]; then
            echo "${host_path}|${container_path}"
        fi
    done || true
}

# Report the owner or named ACL entry after the mask, not just raw bits.
_acl_check_access() {
    local path="$1" uid="$2" mode="${3:-access}"
    if [[ ! -e "$path" ]]; then echo path_missing; return; fi
    getfacl -cpnE -- "$path" | awk -F: -v uid="$uid" -v owner="$(stat -c %u -- "$path")" -v mode="$mode" '
        /^default:/ { if (mode != "default") next; sub(/^default:/, "") ; isdef=1 }
        mode=="default" && !isdef { next }
        $1=="user" && $2=="" { own=$3 }
        $1=="user" && $2!="" && $2==uid { perms=$3 }
        $1=="mask" { mask=$3 }
        END {
            if (mode!="default" && uid==owner) print own
            else if (!perms) print "None"
            else {
                for (i=1; i<=3; i++) printf "%s", (mask && substr(mask,i,1)=="-" ? "-" : substr(perms,i,1))
                print ""
            }
        }'
}

# _acl_get_owner <host_path>
_acl_get_owner() {
    local host_path="$1"
    if [[ ! -e "$host_path" ]]; then
        echo "N/A (path missing)"
        return
    fi
    stat -c '%U:%G' "$host_path" 2>/dev/null || echo "unknown:unknown"
}

# ─── Inspect logic ──────────────────────────────────────────────────
# _acl_inspect_data <vmid>
#   Runs the full inspection and prints structured data.
#   Sets global array _ACL_RESULTS with result lines for grant to reuse.
#   Each result line: "host_path|container_path|owner|service_user|service_uid|mapped_uid|access|recommendation"
declare -a _ACL_RESULTS=()

_acl_inspect_data() {
    local vmid="$1"

    [[ "$vmid" =~ ^[1-9][0-9]+$ ]] || { log_error "Invalid VMID"; return 2; }
    require_cmd pct "Proxmox container toolkit"
    require_cmd getfacl "ACL inspection tool"
    require_cmd lxc-info "LXC runtime information"

    local config
    config="$(_acl_get_config "$vmid")"

    local hostname
    hostname="$(_acl_get_hostname "$config")"

    _ACL_RESULTS=()
    # Check bind mounts
    local mounts_raw
    mounts_raw="$(_acl_parse_bind_mounts "$config")"
    if [[ -z "$mounts_raw" ]]; then
        if [[ "${HOMELAB_JSON}" == "true" ]]; then
            json_start
            json_add_string "vmid" "$vmid"
            json_add_string "hostname" "$hostname"
            json_add_raw "bind_mounts" "[]"
            json_add_string "message" "No bind mounts found"
            json_end
        else
            log_warn "No bind mounts found for container ${vmid} (${hostname})."
            log_info "To add a bind mount in Proxmox, run on the host:"
            log_info "  pct set ${vmid} -mp0 /srv/data/yourfolder,mp=/yourfolder"
        fi
        return 0
    fi

    local mounts
    mounts="$(_acl_expand_mounts "$mounts_raw")"

    local is_unprivileged=false uid_offset=0 container_pid uid_map
    if _acl_is_unprivileged "$config"; then is_unprivileged=true; fi
    container_pid="$(lxc-info -n "$vmid" -p -H 2>/dev/null || true)"
    if [[ ! "$container_pid" =~ ^[1-9][0-9]*$ || ! -r "/proc/$container_pid/uid_map" ]]; then
        log_error "Start CT $vmid to verify its service and UID map before managing ACLs."
        return 1
    fi
    uid_map="/proc/$container_pid/uid_map"
    uid_offset="$(_acl_map_uid 0 "$uid_map")"
    [[ "$HOMELAB_JSON" == true ]] || log_info "Checking live service UIDs and bind mounts..."
    local service_users_list
    service_users_list="$(_acl_detect_service_users "$vmid" "$config")" || return 1

    if [[ "${HOMELAB_JSON}" != "true" ]]; then
        print_section "Container Info"
        printf "  ${C_BOLD}%-20s${C_RESET} %s\n" "VMID:" "$vmid"
        printf "  ${C_BOLD}%-20s${C_RESET} %s\n" "Hostname:" "$hostname"
    fi

    # JSON array accumulator
    local json_items=""

    while IFS='|' read -r host_path container_path type extra_info; do
        [[ -z "$host_path" ]] && continue
        local owner
        owner="$(_acl_get_owner "$host_path")"

        for service_info in ${service_users_list}; do
            local service_user="${service_info%%:*}"
            local service_uid="${service_info##*:}"
            local mapped_uid access inherited
            if ! mapped_uid="$(_acl_map_uid "$service_uid" "$uid_map")"; then
                log_error "Service UID $service_uid is not mapped in CT $vmid"
                return 1
            fi
            access="$(_acl_check_access "$host_path" "$mapped_uid")"
            inherited="$(_acl_check_access "$host_path" "$mapped_uid" default)"
            local recommendation="OK" active="" host_id="" guest_id=""
            active="$(awk -v mp="$container_path" '$5 == mp {opts=$6 "," $NF} END {print opts}' "/proc/$container_pid/mountinfo")"
            if [[ "$access" == path_missing ]]; then
                recommendation="Path does not exist on host"
            elif [[ "$type" == symlink ]]; then
                recommendation="Review symlink manually"
            elif [[ -z "$active" && "$type" == submount ]] && ! _acl_mount_in_config "$vmid" "$host_path" "$container_path"; then
                recommendation="Add mount entry"
            elif [[ ",$active," == *,shutdown,* ]]; then
                recommendation="Restart container"
            elif [[ ",$active," == *,ro,* ]]; then
                recommendation="Read-only mount"
            else
                host_id="$(stat -Lc '%d:%i' -- "$host_path")"
                guest_id="$(stat -Lc '%d:%i' -- "/proc/$container_pid/root$container_path" 2>/dev/null || true)"
                if [[ -z "$active" || "$host_id" != "$guest_id" ]]; then
                    recommendation="Restart container"
                fi
            fi
            if [[ "$access" != rwx || "$inherited" != rwx ]]; then
                case "$recommendation" in
                    OK) recommendation="Grant RWX" ;;
                    "Add mount entry") recommendation="Add mount entry & Grant RWX" ;;
                esac
            fi

            # Store result for grant reuse
            _ACL_RESULTS+=("${host_path}|${container_path}|${owner}|${service_user}|${service_uid}|${mapped_uid}|${access}|${recommendation}|${type}|${extra_info}")

            if [[ "${HOMELAB_JSON}" == "true" ]]; then
                # Build JSON item
                local item_buf
                local _OUTER_JSON_BUF="$_JSON_BUF"
                local _OUTER_JSON_FIRST="$_JSON_FIRST"
                json_start
                json_add_string "host_path" "$host_path"
                json_add_string "container_path" "$container_path"
                json_add_string "filesystem_owner" "$owner"
                json_add_string "service_user" "$service_user"
                json_add_number "service_uid" "$service_uid"
                json_add_number "mapped_host_uid" "$mapped_uid"
                json_add_bool "unprivileged" "$is_unprivileged"
                json_add_number "uid_offset" "$uid_offset"
                json_add_string "current_access" "$access"
                json_add_string "default_access" "$inherited"
                json_add_string "recommendation" "$recommendation"
                json_add_string "type" "$type"
                json_add_string "extra_info" "$extra_info"
                item_buf="$(_JSON_BUF="$_JSON_BUF" json_end)"
                _JSON_BUF="$_OUTER_JSON_BUF"
                _JSON_FIRST="$_OUTER_JSON_FIRST"

                if [[ -n "$json_items" ]]; then
                    json_items+=","
                fi
                json_items+="$item_buf"
            else
                print_separator
                
                if [[ "$type" == "submount" ]]; then
                    printf "  ${C_BOLD}%-20s${C_RESET} %s → %s (${C_YELLOW}Sub-mount${C_RESET})\n" "Bind Mount:" "$host_path" "$container_path"
                elif [[ "$type" == "symlink" ]]; then
                    printf "  ${C_BOLD}%-20s${C_RESET} %s → %s (${C_YELLOW}Symlink target of %s${C_RESET})\n" "Bind Mount:" "$host_path" "$container_path" "$extra_info"
                else
                    printf "  ${C_BOLD}%-20s${C_RESET} %s → %s\n" "Bind Mount:" "$host_path" "$container_path"
                fi
                
                printf "  ${C_BOLD}%-20s${C_RESET} %s\n" "Filesystem Owner:" "$owner"
                printf "  ${C_BOLD}%-20s${C_RESET} %s (UID %s)\n" "Service User:" "$service_user" "$service_uid"
                printf "  ${C_BOLD}%-20s${C_RESET} %s\n" "Mapped Host UID:" "$mapped_uid"
                printf "  ${C_BOLD}%-20s${C_RESET} %s\n" "Current Access:" "$access"
                printf "  ${C_BOLD}%-20s${C_RESET} %s\n" "Default Access:" "$inherited"
                if [[ "$recommendation" == "OK" ]]; then
                    printf "  ${C_BOLD}%-20s${C_RESET} ${C_GREEN}%s${C_RESET}\n" "Recommendation:" "$recommendation"
                else
                    printf "  ${C_BOLD}%-20s${C_RESET} ${C_YELLOW}%s${C_RESET}\n" "Recommendation:" "$recommendation"
                fi
            fi
        done
    done <<< "$mounts"

    if [[ "${HOMELAB_JSON}" == "true" ]]; then
        json_start
        json_add_string "vmid" "$vmid"
        json_add_string "hostname" "$hostname"
        json_add_bool "unprivileged" "$is_unprivileged"
        json_add_number "uid_offset" "$uid_offset"

        json_add_raw "bind_mounts" "[${json_items}]"
        json_end
    else
        print_separator
    fi
}

# ─── Subcommand: inspect ────────────────────────────────────────────
_acl_inspect() {
    local vmid="${1:-}"
    if [[ -z "$vmid" ]]; then
        log_error "Missing required argument: <vmid>"
        echo ""
        echo "Usage: homelab acl inspect <vmid>"
        exit 2
    fi

    if [[ "${HOMELAB_JSON}" != "true" ]]; then
        print_header "ACL Inspection — Container ${vmid}"
    fi

    _acl_inspect_data "$vmid"
}


# ─── Subcommand: grant ──────────────────────────────────────────────
# Walk only the confirmed mount. Prune bind mounts even on the same device.
_acl_apply_tree() {
    local path="$1" uid="$2" sub
    [[ "$path" == /* && "$path" != / && -d "$path" && "$(realpath -e -- "$path")" == "$path" ]] || return 1
    local -a prune=( -name lost+found )
    while IFS= read -r sub; do
        [[ "$sub" == "$path/"* ]] || continue
        prune+=( -o -path "$sub" )
    done < <(awk '{print $5}' /proc/self/mountinfo)
    # The owner class takes precedence over any named entry for the same UID.
    local -a args=( -xdev '(' "${prune[@]}" ')' -prune -o
        -type d -uid "$uid" -exec setfacl -P -m "u::rwx,d:u:$uid:rwx" -- '{}' +
        -o -type d -exec setfacl -P -m "u:$uid:rwx,d:u:$uid:rwx" -- '{}' + )
    if [[ "${HOMELAB_DIRS_ONLY:-false}" != true ]]; then
        args+=( -o -type f -uid "$uid" -exec setfacl -P -m "u::rwX" -- '{}' +
            -o -type f -exec setfacl -P -m "u:$uid:rwX" -- '{}' + )
    fi
    find -P "$path" "${args[@]}"
}

_acl_grant() {
    local vmid="${1:-}"
    if [[ -z "$vmid" ]]; then
        log_error "Missing required argument: <vmid>"
        echo ""
        echo "Usage: homelab acl grant <vmid>"
        exit 2
    fi

    require_root
    require_cmd setfacl "ACL modification tool"

    local config_changed=false

    if [[ "${HOMELAB_JSON}" != "true" ]]; then
        print_header "ACL Grant — Container ${vmid}"
    fi

    # Run inspect first to gather data (suppress output in JSON mode; text inspect prints its report)
    if [[ "${HOMELAB_JSON}" == "true" ]]; then
        # Capture and discard JSON inspect output; we only need _ACL_RESULTS
        _acl_inspect_data "$vmid" > /dev/null
    else
        _acl_inspect_data "$vmid"
    fi

    if [[ ${#_ACL_RESULTS[@]} -eq 0 ]]; then
        return 0
    fi

    local changes_needed=false failed=false
    local json_grant_items=""

    for result in "${_ACL_RESULTS[@]}"; do
        local host_path container_path owner service_user service_uid mapped_uid access recommendation type extra_info
        IFS='|' read -r host_path container_path owner service_user service_uid mapped_uid access recommendation type extra_info <<< "$result"

        if [[ "$recommendation" == "Read-only mount" || "$type" == symlink ]]; then
            echo "Skipping $host_path ($recommendation)" >&2
            continue
        fi
        # Skip if no changes needed
        if [[ "$recommendation" == "OK" ]]; then
            continue
        fi

        # Skip if only a restart is needed (config already has the entry)
        if [[ "$recommendation" == "Restart container" ]]; then
            continue
        fi

        # Skip if path is missing
        if [[ "$recommendation" == "Path does not exist on host" ]]; then
            log_warn "Skipping ${host_path}: path does not exist on host." >&2
            continue
        fi

        if [[ "$recommendation" == *"Grant RWX"* && -f /etc/homelab/services.conf ]]; then
            if ! (cd "$HOMELAB_ROOT" && /usr/bin/python3 -EsB -m core.scope "$vmid" "$container_path" "$mapped_uid"); then
                echo "Skipped $container_path for UID $mapped_uid. Verify the v2 write scope and mount with homelab inspect $vmid." >&2
                continue
            fi
        fi
        changes_needed=true

        local needs_mount_entry=false
        local needs_acl=false
        if [[ "$recommendation" == *"Add mount entry"* ]]; then
            needs_mount_entry=true
        fi
        if [[ "$recommendation" == *"Grant RWX"* ]]; then
            needs_acl=true
        fi

        local cmd_acl_set="Grant access and default ACLs for UID $mapped_uid on $host_path (each mount separately)"
        local cmd_acl_default="Scope: files and directories"
        if [[ "${HOMELAB_DIRS_ONLY:-false}" == true ]]; then cmd_acl_default="Scope: directories only"; fi
        local dest="${container_path#/}"
        local cmd_config="Add bind mount $host_path at $dest in CT $vmid"

        if [[ "${HOMELAB_JSON}" != "true" ]]; then
            echo ""
            if [[ "$type" == "submount" ]]; then
                print_section "Sub-mount: ${host_path} → ${container_path}"
            elif [[ "$type" == "symlink" ]]; then
                print_section "Symlink target: ${host_path} (target of ${extra_info}) → ${container_path}"
            else
                print_section "Bind Mount: ${host_path} → ${container_path}"
            fi

            if [[ "$needs_mount_entry" == "true" ]]; then
                log_info "Will add mount entry to Proxmox config"
                echo "  ${C_DIM}Config:${C_RESET} lxc.mount.entry: ${host_path} ${dest} none bind,optional,create=dir 0 0"
            fi
            if [[ "$needs_acl" == "true" ]]; then
                log_info "Mapped UID ${mapped_uid} (${service_user}) needs access to ${host_path}"
                echo "  ${C_DIM}Plan:${C_RESET} ${cmd_acl_set}"
                echo "  ${C_DIM}Plan:${C_RESET} ${cmd_acl_default}"
            fi
        fi

        # Dry-run check
        if [[ "${HOMELAB_DRY_RUN}" == "true" ]]; then
            if [[ "$needs_mount_entry" == "true" ]]; then
                dry_run_guard "$cmd_config" >&2
            fi
            if [[ "$needs_acl" == "true" ]]; then
                dry_run_guard "${cmd_acl_set}" >&2
                dry_run_guard "${cmd_acl_default}" >&2
            fi

            if [[ "${HOMELAB_JSON}" == "true" ]]; then
                local item
                item="$(json_object \
                    "host_path" "$host_path" \
                    "container_path" "$container_path" \
                    "mapped_uid" "$mapped_uid" \
                    "type" "$type" \
                    "action" "dry_run" \
                    "needs_mount_entry" "$needs_mount_entry" \
                    "needs_acl" "$needs_acl")"
                if [[ -n "$json_grant_items" ]]; then json_grant_items+=","; fi
                json_grant_items+="$item"
            fi
            continue
        fi

        # Confirm with user
        local confirm_msg="Apply changes for ${host_path}?"
        if [[ "$needs_mount_entry" == "true" && "$needs_acl" == "true" ]]; then
            confirm_msg="Add mount config entry and apply ACLs for ${host_path}?"
        elif [[ "$needs_mount_entry" == "true" ]]; then
            confirm_msg="Add mount config entry for ${host_path}?"
        fi

        if ! confirm "$confirm_msg" >&2; then
            log_warn "Skipped ${host_path}." >&2
            if [[ "${HOMELAB_JSON}" == "true" ]]; then
                local item
                item="$(json_object \
                    "host_path" "$host_path" \
                    "container_path" "$container_path" \
                    "mapped_uid" "$mapped_uid" \
                    "action" "skipped")"
                if [[ -n "$json_grant_items" ]]; then json_grant_items+=","; fi
                json_grant_items+="$item"
            fi
            continue
        fi

        # Apply changes
        local mount_success=true
        if [[ "$needs_mount_entry" == "true" ]]; then
            log_info "Adding mount entry to Proxmox config..." >&2
            if _acl_add_mount_entry "$vmid" "$host_path" "$container_path"; then
                log_ok "Mount entry added to /etc/pve/lxc/${vmid}.conf" >&2
                config_changed=true
            else
                log_error "Failed to write mount entry to config."
                failed=true; mount_success=false
            fi
        fi

        local acl_success=true
        if [[ "$needs_acl" == "true" && "$mount_success" == "true" ]]; then
            log_info "Applying ACLs on ${host_path} (large trees can take several minutes)..." >&2
            if _acl_apply_tree "$host_path" "$mapped_uid"; then
                # Verify
                local new_access
                new_access="$(_acl_check_access "$host_path" "$mapped_uid")"
                if [[ "$new_access" == rwx && "$(_acl_check_access "$host_path" "$mapped_uid" default)" == rwx ]]; then
                    log_ok "ACL applied successfully. New access: ${new_access}" >&2
                else
                    log_error "ACL verification failed for ${host_path}."
                    failed=true; acl_success=false
                fi
            else
                log_error "Failed to apply ACLs on ${host_path}."
                failed=true; acl_success=false
            fi
        fi

        if [[ "$mount_success" == "true" && "$acl_success" == "true" ]]; then
            if [[ "${HOMELAB_JSON}" == "true" ]]; then
                local item
                item="$(json_object \
                    "host_path" "$host_path" \
                    "container_path" "$container_path" \
                    "mapped_uid" "$mapped_uid" \
                    "type" "$type" \
                    "action" "applied")"
                if [[ -n "$json_grant_items" ]]; then json_grant_items+=","; fi
                json_grant_items+="$item"
            fi
        else
            if [[ "${HOMELAB_JSON}" == "true" ]]; then
                local item
                item="$(json_object \
                    "host_path" "$host_path" \
                    "container_path" "$container_path" \
                    "mapped_uid" "$mapped_uid" \
                    "type" "$type" \
                    "action" "failed")"
                if [[ -n "$json_grant_items" ]]; then json_grant_items+=","; fi
                json_grant_items+="$item"
            fi
        fi
    done

    # If config was changed, prompt for container restart
    if [[ "$config_changed" == "true" ]] && [[ "${HOMELAB_DRY_RUN}" != "true" ]]; then
        if [[ "${HOMELAB_JSON}" != "true" ]]; then
            echo ""
            log_info "Container config has been updated. A restart is required for the new mounts to take effect."
            if confirm "Restart container ${vmid} now?"; then
                log_info "Restarting container ${vmid}..."
                if pct reboot "$vmid" 2>/dev/null; then
                    log_ok "Container ${vmid} restarted successfully."
                else
                    log_error "Failed to restart container ${vmid}. Please restart manually: pct reboot ${vmid}"
                fi
            else
                log_warn "Restart skipped. Run 'pct reboot ${vmid}' to apply mount changes."
            fi
        fi
    fi

    if [[ "$changes_needed" == "false" && "$HOMELAB_JSON" != true ]]; then
        log_info "No ACL changes proposed. Check any mount warnings above."
    fi

    if [[ "${HOMELAB_JSON}" == "true" ]]; then
        json_start
        json_add_string "vmid" "$vmid"
        json_add_string "action" "grant"
        json_add_raw "results" "[${json_grant_items}]"
        json_end
    fi
    [[ "$failed" == false ]]
}

# ─── Entry point ────────────────────────────────────────────────────
cmd_acl() {
    local subcmd="${1:-}"
    shift 2>/dev/null || true

    if [[ "${HOMELAB_SCAN_LINKS:-false}" == true && "$subcmd" != inspect ]]; then
        log_error "--scan-links is for inspection only"
        return 2
    fi
    case "$subcmd" in
        inspect)
            _acl_inspect "$@"
            ;;
        grant)
            _acl_grant "$@"
            ;;
        -h|--help|help|"")
            _acl_usage
            ;;
        *)
            log_error "Unknown subcommand: ${subcmd}"
            echo ""
            echo "Run 'homelab acl --help' for usage."
            exit 2
            ;;
    esac
}
