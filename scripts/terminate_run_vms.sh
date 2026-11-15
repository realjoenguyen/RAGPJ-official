#!/bin/bash
# Terminate only VMs belonging to a specific run/session.
# Usage:
#   ./terminate_run_vms.sh <run_dir> [session_id]
#   ./terminate_run_vms.sh --session-only <session_id>
#
# Batches kills per host — one SSH per host, not per VM.

set -euo pipefail

SESSION_ONLY=0
RUN_DIR="${1:-}"
SESSION_ID="${2:-${OSWORLD_RUN_SESSION_ID:-}}"
REMOTE_SESSION_HOSTS=()
if [ "$RUN_DIR" = "--session-only" ]; then
    SESSION_ONLY=1
    RUN_DIR=""
    SESSION_ID="${2:-${OSWORLD_RUN_SESSION_ID:-}}"
    if [ -z "$SESSION_ID" ]; then
        echo "Usage: $0 --session-only <session_id>" >&2
        exit 1
    fi
    [ "$#" -ge 1 ] && shift
    if [ "$#" -ge 1 ] && [ "${1:-}" = "$SESSION_ID" ]; then
        shift
    fi
    REMOTE_SESSION_HOSTS=("$@")
elif [ -z "$RUN_DIR" ] || [ ! -d "$RUN_DIR" ]; then
    echo "Usage: $0 <run_dir> [session_id]" >&2
    exit 1
fi

_find_live_session_owners() {
    local _pid _env
    { ps -eww -o pid= -o uid= -o stat= -o args= 2>/dev/null || true; } |
        awk -v uid="$UID" '
            {
                pid = $1
                process_uid = $2
                stat = $3
                if (pid !~ /^[0-9]+$/ || process_uid != uid || stat ~ /Z/) next
                args = ""
                for (i = 4; i <= NF; i++)
                    args = args (i > 4 ? " " : "") $i
                padded_args = " " args " "
                if (padded_args ~ / run_multienv_gta1[.]py / ||
                    padded_args ~ /\/run_multienv_gta1[.]py /)
                    print pid
            }' |
        while read -r _pid; do
            case "$_pid" in
                ""|*[!0-9]*) continue ;;
            esac
            _env="/proc/$_pid/environ"
            [ -r "$_env" ] || continue
            if tr '\0' '\n' < "$_env" 2>/dev/null |
                grep -Fx \
                    -e "OSWORLD_RUN_SESSION_ID=$SESSION_ID" \
                    -e "RUN_SESSION_ID=$SESSION_ID" >/dev/null; then
                printf '%s\n' "$_pid"
            fi
        done
}

_refuse_live_session_owner() {
    local _owners
    [ -n "$SESSION_ID" ] || return 0
    _owners="$(_find_live_session_owners)"
    [ -n "$_owners" ] || return 0

    if [ "${OSWORLD_RUN_CLEANUP_ALLOW_LIVE_SESSION:-0}" = "1" ]; then
        echo "WARNING: live run_multienv_gta1.py owner(s) $_owners hold session $SESSION_ID; proceeding because OSWORLD_RUN_CLEANUP_ALLOW_LIVE_SESSION=1." >&2
        return 0
    fi

    echo "Refusing VM cleanup: live run_multienv_gta1.py owner(s) $_owners still hold session $SESSION_ID. Stop owner first or set OSWORLD_RUN_CLEANUP_ALLOW_LIVE_SESSION=1 to override." >&2
    return 1
}

if ! _refuse_live_session_owner; then
    exit 1
fi

MANIFEST=""
ORIGINAL_MANIFEST=""
USING_SESSION_MANIFEST=0
MANIFEST_PARSE_PREFILTERED=0
MANIFEST_IS_TEMP=0
if [ "$SESSION_ONLY" -eq 0 ]; then
    MANIFEST="$RUN_DIR/vm_manifest.jsonl"
    if [ -n "$SESSION_ID" ]; then
        _safe_session_id=$(printf '%s' "$SESSION_ID" | sed 's/[^A-Za-z0-9_.-]/_/g' | cut -c1-128)
        [ -n "$_safe_session_id" ] || _safe_session_id="session"
        _session_manifest="$RUN_DIR/vm_manifest_${_safe_session_id}.jsonl"
        if [ -f "$_session_manifest" ]; then
            MANIFEST="$_session_manifest"
            USING_SESSION_MANIFEST=1
        fi
    fi
    if [ ! -f "$MANIFEST" ]; then
        if [ -n "$SESSION_ID" ]; then
            echo "No VM manifest found in $RUN_DIR for session $SESSION_ID — checking session-tagged local VM processes."
            MANIFEST=""
        else
            echo "No vm_manifest.jsonl found in $RUN_DIR — nothing to clean up."
            exit 0
        fi
    fi
    ORIGINAL_MANIFEST="$MANIFEST"
fi

if [ -n "$MANIFEST" ]; then
    echo "VM cleanup manifest: $MANIFEST"
else
    echo "VM cleanup manifest: none"
fi
_manifest_entries=0
if [ -n "$MANIFEST" ]; then
    _manifest_entries=$(wc -l < "$MANIFEST" 2>/dev/null | tr -d '[:space:]' || true)
fi
[ -n "$_manifest_entries" ] || _manifest_entries="unknown"
if [ -n "$SESSION_ID" ]; then
    echo "VM cleanup session: $SESSION_ID"
else
    echo "VM cleanup session: all sessions"
fi
echo "VM cleanup manifest entries: $_manifest_entries"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a; source "$SCRIPT_DIR/.env"; set +a
fi

_parallel="${RUN_CLEANUP_PARALLELISM:-${OSWORLD_RUN_CLEANUP_PARALLELISM:-80}}"
case "$_parallel" in
    ''|*[!0-9]*) _parallel=80 ;;
esac
[ "$_parallel" -gt 0 ] || _parallel=1
_rm_parallel="${RUN_CLEANUP_RM_PARALLELISM:-${OSWORLD_RUN_CLEANUP_RM_PARALLELISM:-$_parallel}}"
case "$_rm_parallel" in
    ''|*[!0-9]*) _rm_parallel="$_parallel" ;;
esac
[ "$_rm_parallel" -gt 0 ] || _rm_parallel=1

_tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/osworld-run-cleanup.XXXXXX")
trap 'rm -rf "$_tmp_dir" 2>/dev/null || true' EXIT
_remote_paths_file="$_tmp_dir/remote_paths"
_remote_ports_file="$_tmp_dir/remote_ports"
_local_paths_file="$_tmp_dir/local_paths"
_local_procs_file="$_tmp_dir/local_procs"
_local_ports_file="$_tmp_dir/local_ports"
_docker_ids_file="$_tmp_dir/docker_ids"
_filtered_manifest_file="$_tmp_dir/manifest.jsonl"
_combined_manifest_file="$_tmp_dir/combined_manifest.jsonl"
_manifest_cleanup_files="$_tmp_dir/manifest_cleanup_files"
: > "$_remote_paths_file"
: > "$_remote_ports_file"
: > "$_local_paths_file"
: > "$_local_procs_file"
: > "$_local_ports_file"
: > "$_docker_ids_file"
: > "$_manifest_cleanup_files"

_safe_manifest_session_id() {
    printf '%s' "$1" | sed 's/[^A-Za-z0-9_.-]/_/g' | cut -c1-128
}

_prepare_manifest_inputs() {
    local _closed_sessions_file="$_tmp_dir/closed_sessions" _session_file
    local _sid _safe_sid _manifest_path _extra_count=0
    [ "$SESSION_ONLY" -eq 0 ] || return 0
    [ -n "$SESSION_ID" ] || return 0
    case "${OSWORLD_RUN_CLEANUP_CLOSED_SESSION_MANIFESTS:-0}" in
        1|true|TRUE|yes|YES|on|ON) ;;
        *) return 0 ;;
    esac

    : > "$_combined_manifest_file"
    if [ -n "$MANIFEST" ] && [ -f "$MANIFEST" ]; then
        grep -F "\"session_id\": \"$SESSION_ID\"" "$MANIFEST" >> "$_combined_manifest_file" 2>/dev/null || true
    fi
    if [ "$USING_SESSION_MANIFEST" -eq 1 ] && [ -n "$MANIFEST" ] && [ -f "$MANIFEST" ]; then
        printf '%s\n' "$MANIFEST" >> "$_manifest_cleanup_files"
    fi

    _session_file="$RUN_DIR/sessions.jsonl"
    [ -f "$_session_file" ] || return 0
    awk -v current="$SESSION_ID" '
    function field(line, name, parts, rest) {
        split(line, parts, "\"" name "\": \"")
        if (!(2 in parts)) return ""
        split(parts[2], rest, "\"")
        return rest[1]
    }
    function scalar_field(line, name, parts, rest, value) {
        value = field(line, name)
        if (value != "") return value
        split(line, parts, "\"" name "\": ")
        if (!(2 in parts)) return ""
        split(parts[2], rest, /[,}]/)
        value = rest[1]
        gsub(/^[[:space:]"]+|[[:space:]"]+$/, "", value)
        return value
    }
    {
        sid = field($0, "session_id")
        end = scalar_field($0, "end")
        if (sid != "" && sid != current && end != "" && end != "null") {
            print sid
        }
    }' "$_session_file" | sort -u > "$_closed_sessions_file"

    while IFS= read -r _sid; do
        [ -n "$_sid" ] || continue
        _safe_sid="$(_safe_manifest_session_id "$_sid")"
        [ -n "$_safe_sid" ] || _safe_sid="session"
        _manifest_path="$RUN_DIR/vm_manifest_${_safe_sid}.jsonl"
        [ -f "$_manifest_path" ] || continue
        [ "$_manifest_path" != "$MANIFEST" ] || continue
        grep -F "\"session_id\": \"$_sid\"" "$_manifest_path" >> "$_combined_manifest_file" 2>/dev/null || true
        printf '%s\n' "$_manifest_path" >> "$_manifest_cleanup_files"
        _extra_count=$((_extra_count + 1))
    done < "$_closed_sessions_file"

    if [ "$_extra_count" -gt 0 ]; then
        echo "VM cleanup closed session manifests: $_extra_count"
        MANIFEST="$_combined_manifest_file"
        MANIFEST_PARSE_PREFILTERED=1
        MANIFEST_IS_TEMP=1
    fi
}

_prepare_manifest_inputs

_parse_manifest() {
    [ -n "$MANIFEST" ] && [ -f "$MANIFEST" ] || return 0

    if [ "$MANIFEST_PARSE_PREFILTERED" -eq 1 ]; then
        cp "$MANIFEST" "$_filtered_manifest_file"
    elif [ -n "$SESSION_ID" ]; then
        grep -F "\"session_id\": \"$SESSION_ID\"" "$MANIFEST" > "$_filtered_manifest_file" 2>/dev/null || true
    else
        cp "$MANIFEST" "$_filtered_manifest_file"
    fi

    awk -v remote_file="$_remote_paths_file" \
        -v remote_port_file="$_remote_ports_file" \
        -v local_file="$_local_paths_file" \
        -v local_proc_file="$_local_procs_file" \
        -v local_port_file="$_local_ports_file" \
        -v docker_file="$_docker_ids_file" '
    function field(line, name, parts, rest) {
        split(line, parts, "\"" name "\": \"")
        if (!(2 in parts)) {
            return ""
        }
        split(parts[2], rest, "\"")
        return rest[1]
    }
    function scalar_field(line, name, parts, rest, value) {
        value = field(line, name)
        if (value != "") {
            return value
        }
        split(line, parts, "\"" name "\": ")
        if (!(2 in parts)) {
            return ""
        }
        split(parts[2], rest, /[,}]/)
        value = rest[1]
        gsub(/^[[:space:]"]+|[[:space:]"]+$/, "", value)
        return value
    }
    function add_path(file, value) {
        if (value != "") {
            print value >> file
        }
    }
    function add_port(file, value) {
        if (value ~ /^[0-9]+$/ && value > 0) {
            print value >> file
        }
    }
    function add_remote_port(file, host, value) {
        if (value ~ /^[0-9]+$/ && value > 0) {
            print host "|" value >> file
        }
    }
    {
        provider = field($0, "provider")
        if (provider == "singularity") {
            host = field($0, "host")
            if (host == "") {
                host = "local"
            }
            remote_base = field($0, "remote_instance_base")
            instance_dir = field($0, "instance_dir")
            overlay_dir = field($0, "overlay_dir")
            storage_dir = field($0, "storage_dir")
            qmp_vmstate_dir = field($0, "qmp_vmstate_dir")
            process_pid = scalar_field($0, "process_pid")
            process_sid = scalar_field($0, "process_sid")

            if (remote_base != "" && host != "local" && host != "localhost" && host != "127.0.0.1") {
                add_path(remote_file, host "|" remote_base)
                add_path(remote_file, host "|" qmp_vmstate_dir)
                add_remote_port(remote_port_file, host, scalar_field($0, "server_port"))
                add_remote_port(remote_port_file, host, scalar_field($0, "vnc_port"))
                add_remote_port(remote_port_file, host, scalar_field($0, "chromium_port"))
                add_remote_port(remote_port_file, host, scalar_field($0, "vlc_port"))
                add_remote_port(remote_port_file, host, scalar_field($0, "monitor_port"))
                add_remote_port(remote_port_file, host, scalar_field($0, "qmp_port"))
                add_remote_port(remote_port_file, host, scalar_field($0, "qga_port"))
                add_remote_port(remote_port_file, host, scalar_field($0, "ssh_port"))
                add_remote_port(remote_port_file, host, scalar_field($0, "rdp_port"))
                add_remote_port(remote_port_file, host, scalar_field($0, "websocket_port"))
            } else {
                if (process_pid != "" || process_sid != "") {
                    print process_pid "," process_sid >> local_proc_file
                }
                add_path(local_file, instance_dir)
                add_path(local_file, overlay_dir)
                add_path(local_file, storage_dir)
                add_path(local_file, qmp_vmstate_dir)
                add_port(local_port_file, scalar_field($0, "server_port"))
                add_port(local_port_file, scalar_field($0, "vnc_port"))
                add_port(local_port_file, scalar_field($0, "chromium_port"))
                add_port(local_port_file, scalar_field($0, "vlc_port"))
                add_port(local_port_file, scalar_field($0, "monitor_port"))
                add_port(local_port_file, scalar_field($0, "qmp_port"))
                add_port(local_port_file, scalar_field($0, "qga_port"))
                add_port(local_port_file, scalar_field($0, "ssh_port"))
                add_port(local_port_file, scalar_field($0, "rdp_port"))
                add_port(local_port_file, scalar_field($0, "websocket_port"))
            }
        } else if (provider == "docker") {
            add_path(docker_file, field($0, "container_id"))
        }
    }
    ' "$_filtered_manifest_file"

    [ ! -s "$_remote_paths_file" ] || sort -u "$_remote_paths_file" -o "$_remote_paths_file"
    [ ! -s "$_remote_ports_file" ] || sort -u "$_remote_ports_file" -o "$_remote_ports_file"
    [ ! -s "$_local_paths_file" ] || sort -u "$_local_paths_file" -o "$_local_paths_file"
    [ ! -s "$_local_procs_file" ] || sort -u "$_local_procs_file" -o "$_local_procs_file"
    [ ! -s "$_local_ports_file" ] || sort -u "$_local_ports_file" -o "$_local_ports_file"
    [ ! -s "$_docker_ids_file" ] || sort -u "$_docker_ids_file" -o "$_docker_ids_file"
}

_parse_manifest

_collect_local_session_vm_pids() {
    local _session_id="$1" _safe_marker _pid _cmd _env
    [ -n "$_session_id" ] || return 0
    _safe_marker="${_session_id//[^A-Za-z0-9_.-]/_}"
    [ -n "$_safe_marker" ] || _safe_marker="$_session_id"

    # One ps snapshot instead of per-PID ps/tr forks: the old /proc loop forked
    # ps+tr for EVERY process on the host (~54s/scan at ~1000 procs) and this
    # scan runs at least twice per cleanup. Filter VM-like processes in awk
    # (same patterns as before), then check session markers only for those few
    # candidates (~0.8s/scan, verified identical output on every branch).
    ps -eww -o pid= -o comm= -o args= 2>/dev/null | awk -v self="$$" '
        {
            pid = $1
            if (pid !~ /^[0-9]+$/ || pid == self) next
            comm = $2
            # rebuild args from $3..NF: field splitting collapses the padded
            # comm column so anchored (^...) patterns match like the old glob
            args = ""
            for (i = 3; i <= NF; i++)
                args = args (i > 3 ? " " : "") $i
            vm = 0
            if (comm ~ /^(qemu|nginx|apptainer|singularity|squashfuse|fuse-overlay)/) vm = 1
            else if (args ~ /^Apptainer runtime parent:/) vm = 1
            else if (args ~ /^apptainer .* run/ || args ~ /\/apptainer .* run/) vm = 1
            else if (args ~ /^singularity .* run/ || args ~ /\/singularity .* run/) vm = 1
            else if (args ~ /^qemu/ || args ~ /\/qemu/) vm = 1
            else if (args ~ /^nginx: master process nginx -e stderr/) vm = 1
            else if (args ~ /^nginx: worker process/) vm = 1
            else if (args ~ /squashfuse/ || args ~ /fuse-overlay/) vm = 1
            if (vm) print pid "\t" args
        }' | {
        while IFS=$'\t' read -r _pid _cmd; do
            [ -n "$_pid" ] || continue
            _env="/proc/$_pid/environ"
            if [ -r "$_env" ]; then
                if tr '\0' '\n' < "$_env" 2>/dev/null | grep -Fxq -e "OSWORLD_RUN_SESSION_ID=$_session_id" -e "RUN_SESSION_ID=$_session_id"; then
                    printf '%s\n' "$_pid"
                    continue
                fi
            fi
            case "$_cmd" in
                *"$_session_id"*) printf '%s\n' "$_pid"; continue ;;
            esac
            if [ "$_safe_marker" != "$_session_id" ]; then
                case "$_cmd" in
                    *"$_safe_marker"*) printf '%s\n' "$_pid" ;;
                esac
            fi
        done
    } | sort -u
}

_kill_local_session_vm_pids() {
    local _pids="$1" _signal="${2:-KILL}" _pid
    local _pid_csv _scope_rows _self_scope _self_sid _self_pgid
    local _sid_csv _pgid_args _pid_args
    [ -n "$_pids" ] || return 0

    _pid_csv=$(
        for _pid in $_pids; do
            case "$_pid" in ""|*[!0-9]*) continue ;; esac
            printf '%s\n' "$_pid"
        done | sort -u | paste -sd, -
    )
    [ -n "$_pid_csv" ] || return 0

    # One scope lookup for all roots. The old loop recursively ran pgrep and
    # three ps commands per root/descendant, then repeated overlapping SID and
    # PGID kills for qemu, squashfuse, and fuse-overlayfs from the same VM.
    _scope_rows=$(ps -o pid= -o sid= -o pgid= -p "$_pid_csv" 2>/dev/null || true)
    [ -n "$_scope_rows" ] || return 0
    _self_scope=$(ps -o sid= -o pgid= -p "$$" 2>/dev/null || true)
    read -r _self_sid _self_pgid <<< "$_self_scope"

    # pkill accepts a comma-separated SID list; bash kill accepts many process
    # groups/PIDs. Signal each unique scope once instead of once per manifest
    # process. Session/PGID signals also cover non-VM helpers in those scopes.
    _sid_csv=$(awk -v self="$_self_sid" '$2 ~ /^[0-9]+$/ && $2 > 0 && $2 != self { print $2 }' \
        <<< "$_scope_rows" | sort -u | paste -sd, -)
    [ -z "$_sid_csv" ] || pkill "-$_signal" -s "$_sid_csv" 2>/dev/null || true

    _pgid_args=$(awk -v self="$_self_pgid" '$3 ~ /^[0-9]+$/ && $3 > 0 && $3 != self { print "-" $3 }' \
        <<< "$_scope_rows" | sort -u | tr '\n' ' ')
    [ -z "$_pgid_args" ] || kill "-$_signal" $_pgid_args 2>/dev/null || true

    _pid_args=$(awk -v self="$$" '$1 ~ /^[0-9]+$/ && $1 > 0 && $1 != self { print $1 }' \
        <<< "$_scope_rows" | sort -u | tr '\n' ' ')
    [ -z "$_pid_args" ] || kill "-$_signal" $_pid_args 2>/dev/null || true
}

_default_final_session_drain_attempts() {
    if [ "$SESSION_ONLY" -eq 1 ]; then
        # A session-only cleanup can race a launcher that has inherited the
        # session marker but has not exec'd into a VM-like process yet.
        echo 5
    else
        # Run-scoped cleanup already stopped and waited for Python workers.
        echo 1
    fi
}

_SESSION_DRAIN_KILLED=0
_drain_local_session_vm_pids() {
    local _session_id="$1" _attempts="${2:-${OSWORLD_RUN_CLEANUP_SESSION_DRAIN_ATTEMPTS:-5}}"
    local _i _pids _count _total=0
    [ -n "$_session_id" ] || return 0
    case "$_attempts" in ''|*[!0-9]*) _attempts=5 ;; esac
    [ "$_attempts" -gt 0 ] || return 0

    for _i in $(seq 1 "$_attempts"); do
        _pids=$(_collect_local_session_vm_pids "$_session_id")
        [ -n "$_pids" ] || {
            [ "$_i" -eq "$_attempts" ] || sleep 0.5
            continue
        }
        _count=$(echo "$_pids" | wc -w)
        _total=$((_total + _count))
        _SESSION_DRAIN_KILLED=$((_SESSION_DRAIN_KILLED + _count))
        echo "Local singularity cleanup: $_count session process(es)..."
        _kill_local_session_vm_pids "$_pids" TERM
        sleep 0.2
        _kill_local_session_vm_pids "$_pids" KILL
        sleep 0.5
    done
    return 0
}

_REMOTE_SESSION_DRAIN_KILLED=0
_drain_remote_session_vm_pids() {
    local _host="$1" _session_id="$2"
    local _attempts="${3:-${OSWORLD_RUN_CLEANUP_SESSION_DRAIN_ATTEMPTS:-5}}"
    local _session_q _attempts_q _result _tag _count
    [ -n "$_host" ] && [ -n "$_session_id" ] || return 0
    case "$_attempts" in ''|*[!0-9]*) _attempts=5 ;; esac
    [ "$_attempts" -gt 0 ] || return 0

    printf -v _session_q '%q' "$_session_id"
    printf -v _attempts_q '%q' "$_attempts"
    _result=$(ssh -o ConnectTimeout=10 -o BatchMode=yes "$_host" \
        "SESSION_ID=$_session_q ATTEMPTS=$_attempts_q bash -s" 2>/dev/null <<'REMOTE_EOF' || true
set +e

_collect_remote_session_vm_pids() {
    local _safe_marker _pid _cmd _env
    [ -n "$SESSION_ID" ] || return 0
    _safe_marker="${SESSION_ID//[^A-Za-z0-9_.-]/_}"
    [ -n "$_safe_marker" ] || _safe_marker="$SESSION_ID"

    # One ps snapshot instead of per-PID ps/tr forks (mirrors
    # _collect_local_session_vm_pids; this runs up to ATTEMPTS times per host).
    ps -eww -o pid= -o comm= -o args= 2>/dev/null | awk -v self="$$" '
        {
            pid = $1
            if (pid !~ /^[0-9]+$/ || pid == self) next
            comm = $2
            # rebuild args from $3..NF: field splitting collapses the padded
            # comm column so anchored (^...) patterns match like the old glob
            args = ""
            for (i = 3; i <= NF; i++)
                args = args (i > 3 ? " " : "") $i
            vm = 0
            if (comm ~ /^(qemu|nginx|apptainer|singularity|squashfuse|fuse-overlay)/) vm = 1
            else if (args ~ /^Apptainer runtime parent:/) vm = 1
            else if (args ~ /^apptainer .* run/ || args ~ /\/apptainer .* run/) vm = 1
            else if (args ~ /^singularity .* run/ || args ~ /\/singularity .* run/) vm = 1
            else if (args ~ /^qemu/ || args ~ /\/qemu/) vm = 1
            else if (args ~ /^nginx: master process nginx -e stderr/) vm = 1
            else if (args ~ /^nginx: worker process/) vm = 1
            else if (args ~ /squashfuse/ || args ~ /fuse-overlay/) vm = 1
            if (vm) print pid "\t" args
        }' | {
        while IFS=$'\t' read -r _pid _cmd; do
            [ -n "$_pid" ] || continue
            _env="/proc/$_pid/environ"
            if [ -r "$_env" ]; then
                if tr '\0' '\n' < "$_env" 2>/dev/null | grep -Fxq -e "OSWORLD_RUN_SESSION_ID=$SESSION_ID" -e "RUN_SESSION_ID=$SESSION_ID"; then
                    printf '%s\n' "$_pid"
                    continue
                fi
            fi
            case "$_cmd" in
                *"$SESSION_ID"*) printf '%s\n' "$_pid"; continue ;;
            esac
            if [ "$_safe_marker" != "$SESSION_ID" ]; then
                case "$_cmd" in
                    *"$_safe_marker"*) printf '%s\n' "$_pid" ;;
                esac
            fi
        done
    } | sort -u
}

_kill_remote_session_vm_pids() {
    local _pids="$1" _signal="${2:-KILL}" _pid _self_sid _sid _pgid
    [ -n "$_pids" ] || return 0

    _self_sid=$(ps -o sid= -p "$$" 2>/dev/null | tr -d " " || true)
    for _pid in $_pids; do
        case "$_pid" in ""|*[!0-9]*) continue ;; esac
        _sid=$(ps -o sid= -p "$_pid" 2>/dev/null | tr -d " ")
        _pgid=$(ps -o pgid= -p "$_pid" 2>/dev/null | tr -d " ")
        [ -n "$_sid" ] && [ "$_sid" != "$_self_sid" ] && pkill "-$_signal" -s "$_sid" 2>/dev/null || true
        [ -n "$_pgid" ] && kill "-$_signal" -"$_pgid" 2>/dev/null || true
        kill "-$_signal" "$_pid" 2>/dev/null || true
    done
}

_total=0
_i=1
while [ "$_i" -le "$ATTEMPTS" ]; do
    _pids=$(_collect_remote_session_vm_pids)
    if [ -n "$_pids" ]; then
        _count=$(echo "$_pids" | wc -w | tr -d " ")
        [ -n "$_count" ] || _count=0
        _total=$((_total + _count))
        printf 'COUNT %s\n' "$_count"
        _kill_remote_session_vm_pids "$_pids" TERM
        sleep 0.2
        _kill_remote_session_vm_pids "$_pids" KILL
        sleep 0.5
    else
        [ "$_i" -eq "$ATTEMPTS" ] || sleep 0.5
    fi
    _i=$((_i + 1))
done
printf 'TOTAL %s\n' "$_total"
REMOTE_EOF
)

    while read -r _tag _count; do
        case "$_tag" in
            COUNT)
                case "$_count" in ''|*[!0-9]*) _count=0 ;; esac
                [ "$_count" -gt 0 ] || continue
                echo "Remote singularity cleanup on $_host: $_count session process(es)..."
                ;;
            TOTAL)
                case "$_count" in ''|*[!0-9]*) _count=0 ;; esac
                _REMOTE_SESSION_DRAIN_KILLED=$((_REMOTE_SESSION_DRAIN_KILLED + _count))
                ;;
        esac
    done <<< "$_result"
}

_parsed="$(
    if [ -s "$_remote_paths_file" ]; then
        cut -d'|' -f1 "$_remote_paths_file" | sort -u | while IFS= read -r _host; do
            _values=$(awk -F'|' -v host="$_host" '$1 == host { print $2 }' "$_remote_paths_file" | tr '\n' ' ')
            [ -n "$_values" ] && printf 'SING_REMOTE|%s|%s\n' "$_host" "$_values"
        done
    fi
    if [ -s "$_remote_ports_file" ]; then
        cut -d'|' -f1 "$_remote_ports_file" | sort -u | while IFS= read -r _host; do
            _values=$(awk -F'|' -v host="$_host" '$1 == host { print $2 }' "$_remote_ports_file" | tr '\n' ' ')
            [ -n "$_values" ] && printf 'SING_REMOTE_PORT|%s|%s\n' "$_host" "$_values"
        done
    fi
    if [ "$SESSION_ONLY" -eq 1 ] && [ -n "$SESSION_ID" ] && [ ${#REMOTE_SESSION_HOSTS[@]} -gt 0 ]; then
        for _host in "${REMOTE_SESSION_HOSTS[@]}"; do
            case "$_host" in
                ""|local|localhost|127.0.0.1) continue ;;
            esac
            printf 'SING_REMOTE_SESSION|%s|%s\n' "$_host" "$SESSION_ID"
        done
    fi
    # Local cleanup order: PROC first. The PROC step kills each VM's whole setsid
    # session via the manifest's process_sid (pkill -s, run inside set-e-safe
    # xargs subshells), which reaps qemu AND the detached apptainer FUSE helpers
    # (squashfuse, fuse-overlayfs) that share that session. PORT then kills nginx
    # and any remaining qemu by listener port. SING_LOCAL_SESSION runs LAST as a
    # backstop: by then the manifest VMs are gone so it finds nothing to kill,
    # which matters because its kills run directly in the main shell under
    # `set -e` and would abort the script mid-cleanup if they hit a live session.
    if [ -s "$_local_procs_file" ]; then
        _values=$(tr '\n' ' ' < "$_local_procs_file")
        [ -n "$_values" ] && printf 'SING_LOCAL_PROC||%s\n' "$_values"
    fi
    if [ -s "$_local_ports_file" ]; then
        _values=$(tr '\n' ' ' < "$_local_ports_file")
        [ -n "$_values" ] && printf 'SING_LOCAL_PORT||%s\n' "$_values"
    fi
    if [ -s "$_local_paths_file" ]; then
        _values=$(tr '\n' ' ' < "$_local_paths_file")
        [ -n "$_values" ] && printf 'SING_LOCAL||%s\n' "$_values"
    fi
    if [ -n "$SESSION_ID" ]; then
        # Keep a marker record so a manifest containing only a session tag does
        # not take the early "nothing to clean" exit. The actual scan happens
        # once in the final session drain below.
        printf 'SING_LOCAL_SESSION||%s\n' "$SESSION_ID"
    fi
    if [ -s "$_docker_ids_file" ]; then
        _values=$(tr '\n' ' ' < "$_docker_ids_file")
        [ -n "$_values" ] && printf 'DOCKER||%s\n' "$_values"
    fi
)" || true

if [ -z "$_parsed" ]; then
    echo "No VMs to clean up (manifest empty or parse failed)."
    if [ -n "$MANIFEST" ] && { [ "$USING_SESSION_MANIFEST" -eq 1 ] || [ -z "$SESSION_ID" ]; }; then
        rm -f "$MANIFEST" 2>/dev/null || true
    fi
    exit 0
fi

_killed=0
_errors=0
_remote_parallel="${RUN_CLEANUP_REMOTE_PARALLELISM:-${OSWORLD_RUN_CLEANUP_REMOTE_PARALLELISM:-8}}"
case "$_remote_parallel" in
    ''|*[!0-9]*) _remote_parallel=8 ;;
esac
[ "$_remote_parallel" -gt 0 ] || _remote_parallel=1

_cleanup_records_file="$_tmp_dir/cleanup_records"
_remote_records_file="$_tmp_dir/remote_records"
_local_records_file="$_tmp_dir/local_records"
_remote_results_dir="$_tmp_dir/remote_results"
mkdir -p "$_remote_results_dir"
printf '%s\n' "$_parsed" > "$_cleanup_records_file"
: > "$_remote_records_file"
: > "$_local_records_file"
awk -F'|' -v remote="$_remote_records_file" -v local="$_local_records_file" '
    $1 ~ /^SING_REMOTE/ { print > remote; next }
    { print > local }
' "$_cleanup_records_file"

_process_remote_host_records() {
    local _host="$1" _records_file="$2" _result_file="$3"
    local _type _record_host _values _count _remote_killed=0 _remote_errors=0
    local _owner_paths _owner_paths_q _session_q _ports_q _lsof_fallback_q
    _owner_paths=$(awk -F'|' '$1 == "SING_REMOTE" { print $3 }' "$_records_file" | tr ' ' '\n' | awk 'NF' | sort -u)
    printf -v _owner_paths_q '%q' "$_owner_paths"
    printf -v _session_q '%q' "$SESSION_ID"
    while IFS='|' read -r _type _record_host _values; do
        [ -n "$_type" ] || continue
        case "$_type" in
            SING_REMOTE)
                _count=$(echo "$_values" | wc -w)
                echo "Remote singularity cleanup on $_host: $_count artifact path(s)..."
                ssh -o ConnectTimeout=10 -o BatchMode=yes "$_host" "
                    _kill_pid_scope() {
                        kill_pid=\"\$1\"
                        case \"\$kill_pid\" in \"\"|*[!0-9]*) return 0 ;; esac
                        sid=\$(ps -o sid= -p \"\$kill_pid\" 2>/dev/null | tr -d ' ')
                        pgid=\$(ps -o pgid= -p \"\$kill_pid\" 2>/dev/null | tr -d ' ')
                        self_sid=\$(ps -o sid= -p \"\$\$\" 2>/dev/null | tr -d ' ')
                        [ -n \"\$sid\" ] && [ \"\$sid\" != \"\$self_sid\" ] && pkill -9 -s \"\$sid\" 2>/dev/null || true
                        [ -n \"\$pgid\" ] && kill -9 -\"\$pgid\" 2>/dev/null || true
                        kill -9 \"\$kill_pid\" 2>/dev/null || true
                    }
                    _collect_tree_pids() {
                        root_pid=\"\$1\"
                        case \"\$root_pid\" in \"\"|*[!0-9]*) return 0 ;; esac
                        seen=\"\"
                        pending=\"\$root_pid\"
                        while [ -n \"\$pending\" ]; do
                            next=\"\"
                            for tree_pid in \$pending; do
                                case \" \$seen \" in *\" \$tree_pid \"*) continue ;; esac
                                seen=\"\$seen \$tree_pid\"
                                for child_pid in \$(pgrep -P \"\$tree_pid\" 2>/dev/null || true); do
                                    case \" \$seen \$next \" in *\" \$child_pid \"*) ;; *) next=\"\$next \$child_pid\" ;; esac
                                done
                            done
                            pending=\"\$next\"
                        done
                        echo \"\$seen\"
                    }
                    for base in $_values; do
                        if [ -f \"\$base/pid\" ]; then
                            pid=\$(cat \"\$base/pid\" 2>/dev/null)
                            if [ -n \"\$pid\" ]; then
                                tree_pids=\$(_collect_tree_pids \"\$pid\")
                                for tree_pid in \$tree_pids; do
                                    _kill_pid_scope \"\$tree_pid\"
                                done
                            fi
                        fi
                        for qpid in \$(pgrep -f -- \"\$base\" 2>/dev/null || true); do
                            comm=\$(ps -p \"\$qpid\" -o comm= 2>/dev/null | tr -d ' ')
                            case \"\$comm\" in
                                qemu|qemu-system*)
                                    _kill_pid_scope \"\$qpid\"
                                    ;;
                            esac
                        done
                        rm -rf \"\$base\" 2>/dev/null || true
                    done
                " 2>/dev/null && _remote_killed=$((_remote_killed + _count)) || _remote_errors=$((_remote_errors + 1))
                if [ -n "$SESSION_ID" ]; then
                    _REMOTE_SESSION_DRAIN_KILLED=0
                    # Manifest cleanup already stopped the worker and killed the
                    # recorded instances. One backstop scan is sufficient here;
                    # session-only cleanup retains the default retry loop.
                    _drain_remote_session_vm_pids "$_host" "$SESSION_ID" 1
                    _remote_killed=$((_remote_killed + _REMOTE_SESSION_DRAIN_KILLED))
                fi
                ;;
            SING_REMOTE_PORT)
                _count=$(echo "$_values" | wc -w)
                echo "Remote singularity cleanup on $_host: $_count listener port(s)..."
                printf -v _ports_q '%q' "$_values"
                printf -v _lsof_fallback_q '%q' "${OSWORLD_RUN_CLEANUP_LSOF_FALLBACK:-0}"
                ssh -o ConnectTimeout=10 -o BatchMode=yes "$_host" "
                    expected_session=$_session_q
                    owner_paths=$_owner_paths_q
                    target_ports=$_ports_q
                    lsof_fallback=$_lsof_fallback_q
                    _kill_pid_scope() {
                        kill_pid=\"\$1\"
                        case \"\$kill_pid\" in \"\"|*[!0-9]*) return 0 ;; esac
                        sid=\$(ps -o sid= -p \"\$kill_pid\" 2>/dev/null | tr -d ' ')
                        pgid=\$(ps -o pgid= -p \"\$kill_pid\" 2>/dev/null | tr -d ' ')
                        self_sid=\$(ps -o sid= -p \"\$\$\" 2>/dev/null | tr -d ' ')
                        [ -n \"\$sid\" ] && [ \"\$sid\" != \"\$self_sid\" ] && pkill -9 -s \"\$sid\" 2>/dev/null || true
                        [ -n \"\$pgid\" ] && kill -9 -\"\$pgid\" 2>/dev/null || true
                        kill -9 \"\$kill_pid\" 2>/dev/null || true
                    }
                    _pid_owned_by_cleanup() {
                        marker_pid=\"\$1\"
                        [ -n \"\$expected_session\" ] || return 1
                        if [ -r \"/proc/\$marker_pid/environ\" ] &&
                           tr '\0' '\n' < \"/proc/\$marker_pid/environ\" 2>/dev/null |
                               grep -Fxq \
                                   -e \"OSWORLD_RUN_SESSION_ID=\$expected_session\" \
                                   -e \"RUN_SESSION_ID=\$expected_session\"; then
                            return 0
                        fi
                        marker_sid=\$(ps -o sid= -p \"\$marker_pid\" 2>/dev/null | tr -d ' ')
                        case \"\$marker_sid\" in \"\"|*[!0-9]*) return 1 ;; esac
                        scope_args=\$(ps -ww -s \"\$marker_sid\" -o args= 2>/dev/null || true)
                        for owner_path in \$owner_paths; do
                            case \"\$owner_path\" in /*) ;; *) continue ;; esac
                            [ \"\${#owner_path}\" -ge 16 ] || continue
                            if printf '%s\n' \"\$scope_args\" | grep -Fq -- \"\$owner_path\"; then
                                return 0
                            fi
                        done
                        return 1
                    }
                    pids=\"\"
                    ss_available=0
                    if command -v ss >/dev/null 2>&1; then
                        ss_snapshot=\$(ss -H -ltnp 2>/dev/null) && ss_available=1 || true
                        if [ \"\$ss_available\" -eq 1 ]; then
                            pids=\"\$pids \$(printf '%s\n' \"\$ss_snapshot\" | awk -v ports=\"\$target_ports\" '
                                BEGIN {
                                    count = split(ports, requested, /[[:space:]]+/)
                                    for (i = 1; i <= count; i++)
                                        if (requested[i] ~ /^[0-9]+$/) wanted[requested[i]] = 1
                                }
                                {
                                    endpoint = \$4
                                    sub(/^.*:/, \"\", endpoint)
                                    if (!(endpoint in wanted)) next
                                    line = \$0
                                    while (match(line, /pid=[0-9]+/)) {
                                        print substr(line, RSTART + 4, RLENGTH - 4)
                                        line = substr(line, RSTART + RLENGTH)
                                    }
                                }
                            ' || true)\"
                        fi
                    fi
                    if { [ \"\$ss_available\" -eq 0 ] || [ \"\$lsof_fallback\" = 1 ]; } &&
                       command -v lsof >/dev/null 2>&1; then
                        for port in \$target_ports; do
                            case \"\$port\" in \"\"|*[!0-9]*) continue ;; esac
                            pids=\"\$pids \$(lsof -nP -iTCP:\"\$port\" -sTCP:LISTEN -t 2>/dev/null || true)\"
                        done
                    fi
                    for port_pid in \$(printf '%s\n' \$pids | awk 'NF' | sort -u); do
                            comm=\$(ps -p \"\$port_pid\" -o comm= 2>/dev/null | tr -d ' ')
                            cmd=\$(tr '\0' ' ' < \"/proc/\$port_pid/cmdline\" 2>/dev/null || true)
                            killable=0
                            case \"\$comm\" in
                                qemu|qemu-system*|nginx*|starter*|app*|singularity*|apptainer*|squashfuse*|fuse-overlay*)
                                    killable=1
                                    ;;
                            esac
                            if [ \"\$killable\" -eq 0 ]; then
                                case \"\$cmd\" in
                                    qemu*|*/qemu*|nginx:\ master\ process\ nginx\ -e\ stderr*|nginx:\ worker\ process*|apptainer\ *\ run*|*/apptainer\ *\ run*|singularity\ *\ run*|*/singularity\ *\ run*|*squashfuse*|*fuse-overlay*)
                                        killable=1
                                        ;;
                                esac
                            fi
                            [ \"\$killable\" -eq 1 ] || continue
                            _pid_owned_by_cleanup \"\$port_pid\" || continue
                            _kill_pid_scope \"\$port_pid\"
                    done
                " 2>/dev/null && _remote_killed=$((_remote_killed + _count)) || _remote_errors=$((_remote_errors + 1))
                ;;
            SING_REMOTE_SESSION)
                _REMOTE_SESSION_DRAIN_KILLED=0
                _drain_remote_session_vm_pids "$_host" "$_values"
                _remote_killed=$((_remote_killed + _REMOTE_SESSION_DRAIN_KILLED))
                ;;
        esac
    done < "$_records_file"
    printf '%s %s\n' "$_remote_killed" "$_remote_errors" > "$_result_file"
}

_remote_job_pids=""
_remote_result_files=""
if [ -s "$_remote_records_file" ]; then
    _remote_hosts_file="$_tmp_dir/remote_hosts"
    cut -d'|' -f2 "$_remote_records_file" | awk 'NF' | sort -u > "$_remote_hosts_file"
    _remote_host_count=$(wc -l < "$_remote_hosts_file" 2>/dev/null | tr -d '[:space:]' || true)
    [ -n "$_remote_host_count" ] || _remote_host_count=0
    [ "$_remote_host_count" -le 1 ] || echo "Remote singularity cleanup: $_remote_host_count host(s) with parallelism $_remote_parallel..."
    while IFS= read -r _remote_host; do
        [ -n "$_remote_host" ] || continue
        _safe_remote_host=$(printf '%s' "$_remote_host" | sed 's/[^A-Za-z0-9_.-]/_/g')
        [ -n "$_safe_remote_host" ] || _safe_remote_host="host"
        _remote_host_records="$_tmp_dir/remote_records_${_safe_remote_host}"
        _remote_result_file="$_remote_results_dir/${_safe_remote_host}.result"
        awk -F'|' -v host="$_remote_host" '$2 == host { print }' "$_remote_records_file" > "$_remote_host_records"
        while [ "$(jobs -pr | wc -l | tr -d '[:space:]')" -ge "$_remote_parallel" ]; do
            sleep 0.1
        done
        _process_remote_host_records "$_remote_host" "$_remote_host_records" "$_remote_result_file" &
        _remote_job_pids="$_remote_job_pids $!"
        _remote_result_files="$_remote_result_files $_remote_result_file"
    done < "$_remote_hosts_file"
fi

while IFS='|' read -r _type _host _values; do
    case "$_type" in
        SING_REMOTE)
            # One SSH to kill all VMs on this remote host
            _count=$(echo "$_values" | wc -w)
            echo "Remote singularity cleanup on $_host: $_count artifact path(s)..."
            ssh -o ConnectTimeout=10 -o BatchMode=yes "$_host" "
                _kill_pid_scope() {
                    kill_pid=\"\$1\"
                    case \"\$kill_pid\" in \"\"|*[!0-9]*) return 0 ;; esac
                    sid=\$(ps -o sid= -p \"\$kill_pid\" 2>/dev/null | tr -d ' ')
                    pgid=\$(ps -o pgid= -p \"\$kill_pid\" 2>/dev/null | tr -d ' ')
                    self_sid=\$(ps -o sid= -p \"\$\$\" 2>/dev/null | tr -d ' ')
                    [ -n \"\$sid\" ] && [ \"\$sid\" != \"\$self_sid\" ] && pkill -9 -s \"\$sid\" 2>/dev/null || true
                    [ -n \"\$pgid\" ] && kill -9 -\"\$pgid\" 2>/dev/null || true
                    kill -9 \"\$kill_pid\" 2>/dev/null || true
                }
                _collect_tree_pids() {
                    root_pid=\"\$1\"
                    case \"\$root_pid\" in \"\"|*[!0-9]*) return 0 ;; esac
                    seen=\"\"
                    pending=\"\$root_pid\"
                    while [ -n \"\$pending\" ]; do
                        next=\"\"
                        for tree_pid in \$pending; do
                            case \" \$seen \" in *\" \$tree_pid \"*) continue ;; esac
                            seen=\"\$seen \$tree_pid\"
                            for child_pid in \$(pgrep -P \"\$tree_pid\" 2>/dev/null || true); do
                                case \" \$seen \$next \" in *\" \$child_pid \"*) ;; *) next=\"\$next \$child_pid\" ;; esac
                            done
                        done
                        pending=\"\$next\"
                    done
                    echo \"\$seen\"
                }
                for base in $_values; do
                    if [ -f \"\$base/pid\" ]; then
                        pid=\$(cat \"\$base/pid\" 2>/dev/null)
                        if [ -n \"\$pid\" ]; then
                            tree_pids=\$(_collect_tree_pids \"\$pid\")
                            for tree_pid in \$tree_pids; do
                                _kill_pid_scope \"\$tree_pid\"
                            done
                        fi
                    fi
                    for qpid in \$(pgrep -f -- \"\$base\" 2>/dev/null || true); do
                        comm=\$(ps -p \"\$qpid\" -o comm= 2>/dev/null | tr -d ' ')
                        case \"\$comm\" in
                            qemu|qemu-system*)
                                _kill_pid_scope \"\$qpid\"
                                ;;
                        esac
                    done
                    rm -rf \"\$base\" 2>/dev/null || true
                done
            " 2>/dev/null && _killed=$((_killed + _count)) || _errors=$((_errors + 1))
            if [ -n "$SESSION_ID" ]; then
                _REMOTE_SESSION_DRAIN_KILLED=0
                _drain_remote_session_vm_pids "$_host" "$SESSION_ID"
                _killed=$((_killed + _REMOTE_SESSION_DRAIN_KILLED))
            fi
            ;;
        SING_REMOTE_PORT)
            _count=$(echo "$_values" | wc -w)
            echo "Remote singularity cleanup on $_host: $_count listener port(s)..."
            ssh -o ConnectTimeout=10 -o BatchMode=yes "$_host" "
                _kill_pid_scope() {
                    kill_pid=\"\$1\"
                    case \"\$kill_pid\" in \"\"|*[!0-9]*) return 0 ;; esac
                    sid=\$(ps -o sid= -p \"\$kill_pid\" 2>/dev/null | tr -d ' ')
                    pgid=\$(ps -o pgid= -p \"\$kill_pid\" 2>/dev/null | tr -d ' ')
                    self_sid=\$(ps -o sid= -p \"\$\$\" 2>/dev/null | tr -d ' ')
                    [ -n \"\$sid\" ] && [ \"\$sid\" != \"\$self_sid\" ] && pkill -9 -s \"\$sid\" 2>/dev/null || true
                    [ -n \"\$pgid\" ] && kill -9 -\"\$pgid\" 2>/dev/null || true
                    kill -9 \"\$kill_pid\" 2>/dev/null || true
                }
                for port in $_values; do
                    case \"\$port\" in \"\"|*[!0-9]*) continue ;; esac
                    pids=\"\"
                    if command -v ss >/dev/null 2>&1; then
                        pids=\"\$pids \$(ss -H -ltnp 2>/dev/null | grep -E \":\${port}[[:space:]]\" | sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' || true)\"
                    fi
                    if command -v lsof >/dev/null 2>&1; then
                        pids=\"\$pids \$(lsof -nP -iTCP:\"\$port\" -sTCP:LISTEN -t 2>/dev/null || true)\"
                    fi
                    for port_pid in \$(printf '%s\n' \$pids | awk 'NF' | sort -u); do
                        comm=\$(ps -p \"\$port_pid\" -o comm= 2>/dev/null | tr -d ' ')
                        cmd=\$(tr '\0' ' ' < \"/proc/\$port_pid/cmdline\" 2>/dev/null || true)
                        case \"\$comm\" in
                            qemu|qemu-system*|nginx*|starter*|app*|singularity*|apptainer*|squashfuse*|fuse-overlay*)
                                _kill_pid_scope \"\$port_pid\"
                                continue
                                ;;
                        esac
                        case \"\$cmd\" in
                            qemu*|*/qemu*|nginx:\ master\ process\ nginx\ -e\ stderr*|nginx:\ worker\ process*|apptainer\ *\ run*|*/apptainer\ *\ run*|singularity\ *\ run*|*/singularity\ *\ run*|*squashfuse*|*fuse-overlay*)
                                _kill_pid_scope \"\$port_pid\"
                                ;;
                        esac
                    done
                done
            " 2>/dev/null && _killed=$((_killed + _count)) || _errors=$((_errors + 1))
            ;;
        SING_REMOTE_SESSION)
            _REMOTE_SESSION_DRAIN_KILLED=0
            _drain_remote_session_vm_pids "$_host" "$_values"
            _killed=$((_killed + _REMOTE_SESSION_DRAIN_KILLED))
            ;;
        SING_LOCAL_PROC)
            _count=$(echo "$_values" | wc -w)
            echo "Local singularity cleanup: $_count launcher process(es)..."
            printf '%s\n' $_values | xargs -r -n1 -P "$_parallel" bash -c '
                _collect_tree_pids() {
                    _root_pid="$1"
                    case "$_root_pid" in ""|*[!0-9]*) return 0 ;; esac
                    _seen=""
                    _pending="$_root_pid"
                    while [ -n "$_pending" ]; do
                        _next=""
                        for _tree_pid in $_pending; do
                            case " $_seen " in *" $_tree_pid "*) continue ;; esac
                            _seen="$_seen $_tree_pid"
                            for _child_pid in $(pgrep -P "$_tree_pid" 2>/dev/null || true); do
                                case " $_seen $_next " in *" $_child_pid "*) ;; *) _next="$_next $_child_pid" ;; esac
                            done
                        done
                        _pending="$_next"
                    done
                    echo "$_seen"
                }

                _kill_pid_scope() {
                    _kill_pid="$1"
                    _signal="${2:-KILL}"
                    case "$_kill_pid" in ""|*[!0-9]*) return 0 ;; esac
                    _self_sid=$(ps -o sid= -p "$$" 2>/dev/null | tr -d " " || true)
                    _sid=$(ps -o sid= -p "$_kill_pid" 2>/dev/null | tr -d " ")
                    _pgid=$(ps -o pgid= -p "$_kill_pid" 2>/dev/null | tr -d " ")
                    [ -n "$_sid" ] && [ "$_sid" != "$_self_sid" ] && pkill "-$_signal" -s "$_sid" 2>/dev/null || true
                    [ -n "$_pgid" ] && kill "-$_signal" -"$_pgid" 2>/dev/null || true
                    kill "-$_signal" "$_kill_pid" 2>/dev/null || true
                }

                _entry="$1"
                _pid="${_entry%%,*}"
                _sid="${_entry#*,}"
                [ "$_sid" != "$_entry" ] || _sid=""
                case "$_pid" in ""|*[!0-9]*) _pid="" ;; esac
                case "$_sid" in ""|*[!0-9]*) _sid="" ;; esac

                _self_sid=$(ps -o sid= -p "$$" 2>/dev/null | tr -d " " || true)
                _tree_pids=""
                if [ -n "$_pid" ]; then
                    _tree_pids=$(_collect_tree_pids "$_pid")
                fi
                for _tree_pid in $_tree_pids; do
                    _kill_pid_scope "$_tree_pid" TERM
                done
                if [ -n "$_sid" ] && [ "$_sid" != "$_self_sid" ]; then
                    pkill -TERM -s "$_sid" 2>/dev/null || true
                fi
                if [ -n "$_pid" ]; then
                    _pgid=$(ps -o pgid= -p "$_pid" 2>/dev/null | tr -d " ")
                    [ -n "$_pgid" ] && kill -TERM -"$_pgid" 2>/dev/null || true
                    kill -TERM "$_pid" 2>/dev/null || true
                fi
                sleep 0.2
                for _tree_pid in $_tree_pids; do
                    _kill_pid_scope "$_tree_pid" KILL
                done
                if [ -n "$_sid" ] && [ "$_sid" != "$_self_sid" ]; then
                    pkill -KILL -s "$_sid" 2>/dev/null || true
                fi
                if [ -n "$_pid" ]; then
                    _pgid=$(ps -o pgid= -p "$_pid" 2>/dev/null | tr -d " ")
                    [ -n "$_pgid" ] && kill -KILL -"$_pgid" 2>/dev/null || true
                    kill -KILL "$_pid" 2>/dev/null || true
                fi
            ' _
            _killed=$((_killed + _count))
            ;;
        SING_LOCAL_PORT)
            _count=$(echo "$_values" | wc -w)
            echo "Local singularity cleanup: $_count listener port(s)..."
            # Snapshot the listener table ONCE instead of running ss + lsof per
            # port. On a loaded host (dozens of VMs, hundreds of qemu fds) the old
            # per-port loop ran `ss` (full dump) AND `lsof` (stats every fd of
            # every process) once per port; with 470 ports that dominated Ctrl+C
            # cleanup. `ss` reports the owning pid for our own sockets, so one
            # snapshot resolves the killable listeners. Avoid falling back to
            # `lsof` for every unresolved/stale manifest port by default; set
            # OSWORLD_RUN_CLEANUP_LSOF_FALLBACK=1 to force that slower path.
            _port_map="$_tmp_dir/port_pid_map"
            _target_ports="$_tmp_dir/port_targets"
            _port_kill_pids="$_tmp_dir/port_kill_pids"
            _ss_available=0
            : > "$_port_map"
            : > "$_port_kill_pids"
            printf '%s\n' $_values | awk 'NF' | sort -u > "$_target_ports"
            if command -v ss >/dev/null 2>&1; then
                if ss -H -ltnp 2>/dev/null | awk '
                    {
                        np = split($4, _a, ":")
                        port = _a[np]
                        if (port !~ /^[0-9]+$/) next
                        line = $0
                        while (match(line, /pid=[0-9]+/)) {
                            print port, substr(line, RSTART + 4, RLENGTH - 4)
                            line = substr(line, RSTART + RLENGTH)
                        }
                    }' | sort -u > "$_port_map"; then
                    _ss_available=1
                fi
            fi
            # pids listening on a target port, resolved from the single snapshot
            awk 'NR==FNR { want[$1]=1; next } ($1 in want) { print $2 }' \
                "$_target_ports" "$_port_map" >> "$_port_kill_pids" 2>/dev/null || true
            # fallback: lsof only when ss is unavailable, unless explicitly forced
            _use_lsof=0
            if [ "$_ss_available" -eq 0 ]; then
                _use_lsof=1
            else
                case "${OSWORLD_RUN_CLEANUP_LSOF_FALLBACK:-}" in
                    1|true|TRUE|yes|YES|always|ALWAYS) _use_lsof=1 ;;
                esac
            fi
            if [ "$_use_lsof" -eq 1 ] && command -v lsof >/dev/null 2>&1; then
                awk 'NR==FNR { seen[$1]=1; next } !($1 in seen) { print $1 }' \
                    "$_port_map" "$_target_ports" 2>/dev/null | while IFS= read -r _mp; do
                    case "$_mp" in ""|*[!0-9]*) continue ;; esac
                    lsof -nP -iTCP:"$_mp" -sTCP:LISTEN -t 2>/dev/null || true
                done >> "$_port_kill_pids"
            fi
            if [ -s "$_port_kill_pids" ]; then
                sort -u "$_port_kill_pids" -o "$_port_kill_pids" 2>/dev/null || true
                xargs -r -n1 -P "$_parallel" bash -c '
                    _expected_session="$1"
                    _owner_paths_file="$2"
                    _pid="$3"
                    case "$_pid" in ""|*[!0-9]*) exit 0 ;; esac
                    _comm=$(ps -p "$_pid" -o comm= 2>/dev/null | tr -d " ")
                    case "$_comm" in
                        qemu|qemu-system*|nginx*|starter*|app*|singularity*|apptainer*|squashfuse*|fuse-overlay*)
                            # A listener port can be reused after its manifest
                            # owner exits. Port + process name alone must never
                            # authorize killing a newer run. Require exact run
                            # marker or a unique manifest path in this process
                            # session; otherwise fail closed.
                            [ -n "$_expected_session" ] || exit 0
                            _owned=0
                            if [ -r "/proc/$_pid/environ" ] && \
                               tr "\0" "\n" < "/proc/$_pid/environ" 2>/dev/null | \
                                   grep -Fxq \
                                       -e "OSWORLD_RUN_SESSION_ID=$_expected_session" \
                                       -e "RUN_SESSION_ID=$_expected_session"; then
                                _owned=1
                            fi
                            if [ "$_owned" -eq 0 ] && [ -s "$_owner_paths_file" ]; then
                                _pid_sid=$(ps -o sid= -p "$_pid" 2>/dev/null | tr -d " ")
                                case "$_pid_sid" in
                                    ""|*[!0-9]*) ;;
                                    *)
                                        _scope_args=$(ps -ww -s "$_pid_sid" -o args= 2>/dev/null || true)
                                        while IFS= read -r _owner_path; do
                                            case "$_owner_path" in /*) ;; *) continue ;; esac
                                            [ "${#_owner_path}" -ge 16 ] || continue
                                            if printf "%s\n" "$_scope_args" | grep -Fq -- "$_owner_path"; then
                                                _owned=1
                                                break
                                            fi
                                        done < "$_owner_paths_file"
                                        ;;
                                esac
                            fi
                            [ "$_owned" -eq 1 ] || exit 0
                            _self_sid=$(ps -o sid= -p "$$" 2>/dev/null | tr -d " " || true)
                            _sid=$(ps -o sid= -p "$_pid" 2>/dev/null | tr -d " ")
                            _pgid=$(ps -o pgid= -p "$_pid" 2>/dev/null | tr -d " ")
                            [ -n "$_sid" ] && [ "$_sid" != "$_self_sid" ] && pkill -KILL -s "$_sid" 2>/dev/null || true
                            [ -n "$_pgid" ] && kill -9 -"$_pgid" 2>/dev/null || kill -9 "$_pid" 2>/dev/null || true
                            ;;
                    esac
                ' _ "$SESSION_ID" "$_local_paths_file" < "$_port_kill_pids"
            fi
            _killed=$((_killed + _count))
            ;;
        SING_LOCAL)
            # Kill local singularity VMs
            _count=$(echo "$_values" | wc -w)
            echo "Local singularity cleanup: $_count artifact path(s)..."
            _local_artifact_targets="$_tmp_dir/local_artifact_targets"
            _local_artifact_existing_targets="$_tmp_dir/local_artifact_existing_targets"
            _local_artifact_kill_pids="$_tmp_dir/local_artifact_kill_pids"
            _existing_count=0
            : > "$_local_artifact_kill_pids"
            : > "$_local_artifact_existing_targets"
            printf '%s\n' $_values | awk 'NF' | sort -u > "$_local_artifact_targets"
            while IFS= read -r _artifact_target; do
                [ -n "$_artifact_target" ] || continue
                [ -e "$_artifact_target" ] || [ -L "$_artifact_target" ] || continue
                printf '%s\n' "$_artifact_target"
            done < "$_local_artifact_targets" > "$_local_artifact_existing_targets"
            _existing_count=$(awk 'NF { n++ } END { print n + 0 }' "$_local_artifact_existing_targets")
            if [ "$_existing_count" -gt 0 ]; then
                echo "Local singularity cleanup: removing $_existing_count existing artifact path(s) with parallelism $_rm_parallel..."
            fi
            awk '
                {
                    _pid = ""
                    if ((getline _pid < ($0 "/pid")) > 0) {
                        gsub(/^[[:space:]]+|[[:space:]]+$/, "", _pid)
                        if (_pid ~ /^[0-9]+$/) print _pid
                    }
                    close($0 "/pid")
                }
            ' "$_local_artifact_existing_targets" >> "$_local_artifact_kill_pids" 2>/dev/null || true
            if [ ! -s "$_local_procs_file" ]; then
                ps -eww -o pid= -o comm= -o args= 2>/dev/null | awk '
                    NR == FNR {
                        paths[++path_count] = $0
                        next
                    }
                    {
                        pid = $1
                        comm = $2
                        if (pid !~ /^[0-9]+$/) next
                        if (comm !~ /^(qemu|qemu-system.*|nginx.*|starter.*|app.*|singularity.*|apptainer.*|squashfuse.*|fuse-overlay.*)$/) next
                        for (i = 1; i <= path_count; i++) {
                            if (paths[i] != "" && index($0, paths[i])) {
                                print pid
                                next
                            }
                        }
                    }
                ' "$_local_artifact_existing_targets" - >> "$_local_artifact_kill_pids" || true
            fi
            if [ -s "$_local_artifact_kill_pids" ]; then
                sort -u "$_local_artifact_kill_pids" -o "$_local_artifact_kill_pids" 2>/dev/null || true
                xargs -r -n1 -P "$_parallel" bash -c '
                _collect_tree_pids() {
                    _root_pid="$1"
                    case "$_root_pid" in ""|*[!0-9]*) return 0 ;; esac
                    _seen=""
                    _pending="$_root_pid"
                    while [ -n "$_pending" ]; do
                        _next=""
                        for _tree_pid in $_pending; do
                            case " $_seen " in *" $_tree_pid "*) continue ;; esac
                            _seen="$_seen $_tree_pid"
                            for _child_pid in $(pgrep -P "$_tree_pid" 2>/dev/null || true); do
                                case " $_seen $_next " in *" $_child_pid "*) ;; *) _next="$_next $_child_pid" ;; esac
                            done
                        done
                        _pending="$_next"
                    done
                    echo "$_seen"
                }

                _kill_pid_scope() {
                    _kill_pid="$1"
                    case "$_kill_pid" in ""|*[!0-9]*) return 0 ;; esac
                    _self_sid=$(ps -o sid= -p "$$" 2>/dev/null | tr -d " " || true)
                    _sid=$(ps -o sid= -p "$_kill_pid" 2>/dev/null | tr -d " ")
                    _pgid=$(ps -o pgid= -p "$_kill_pid" 2>/dev/null | tr -d " ")
                    [ -n "$_sid" ] && [ "$_sid" != "$_self_sid" ] && pkill -KILL -s "$_sid" 2>/dev/null || true
                    [ -n "$_pgid" ] && kill -9 -"$_pgid" 2>/dev/null || true
                    kill -9 "$_kill_pid" 2>/dev/null || true
                }

                _pid="$1"
                case "$_pid" in ""|*[!0-9]*) exit 0 ;; esac
                for _tree_pid in $(_collect_tree_pids "$_pid"); do
                    _kill_pid_scope "$_tree_pid"
                done
                _kill_pid_scope "$_pid"
                ' _ < "$_local_artifact_kill_pids" || true
            fi
            xargs -r -n1 -P "$_rm_parallel" rm -rf -- < "$_local_artifact_existing_targets" 2>/dev/null || true
            _killed=$((_killed + _count))
            ;;
        SING_LOCAL_SESSION)
            if [ "$SESSION_ONLY" -eq 1 ]; then
                # Immediate session-only sweep, followed by the configurable
                # final retry window. Manifest cleanup uses this as a marker
                # only and lets the final drain perform its single scan.
                _pids=$(_collect_local_session_vm_pids "$_values")
                if [ -n "$_pids" ]; then
                    _count=$(echo "$_pids" | wc -w)
                    echo "Local singularity cleanup: $_count session process(es)..."
                    _kill_local_session_vm_pids "$_pids" TERM
                    sleep 0.2
                    _kill_local_session_vm_pids "$_pids" KILL
                    _killed=$((_killed + _count))
                fi
            fi
            ;;
        DOCKER)
            # One SSH (or local) to kill all docker containers
            _count=$(echo "$_values" | wc -w)
            echo "Docker cleanup: $_count container(s)..."
            _DOCKER_SSH_TARGET=""
            if ! command -v docker &>/dev/null; then
                if [ -n "${DOCKER_SSH_HOST:-}" ]; then
                    _DOCKER_SSH_TARGET="$DOCKER_SSH_HOST"
                elif [ -n "${DOCKER_HOST:-}" ]; then
                    _DOCKER_SSH_TARGET="${DOCKER_HOST#ssh://}"
                    _DOCKER_SSH_TARGET="${_DOCKER_SSH_TARGET%%:*}"
                    _DOCKER_SSH_TARGET="${_DOCKER_SSH_TARGET%%/*}"
                fi
            fi
            if [ -n "$_DOCKER_SSH_TARGET" ]; then
                ssh -o ConnectTimeout=10 -o BatchMode=yes "$_DOCKER_SSH_TARGET" \
                    "docker rm -f $_values" 2>/dev/null \
                    && _killed=$((_killed + _count)) || _errors=$((_errors + 1))
            else
                docker rm -f $_values 2>/dev/null \
                    && _killed=$((_killed + _count)) || _errors=$((_errors + 1))
            fi
            ;;
    esac
done < "$_local_records_file"

if [ -n "$SESSION_ID" ]; then
    _SESSION_DRAIN_KILLED=0
    _default_final_drain_attempts="$(_default_final_session_drain_attempts)"
    _final_drain_attempts="${OSWORLD_RUN_CLEANUP_FINAL_SESSION_DRAIN_ATTEMPTS:-$_default_final_drain_attempts}"
    case "$_final_drain_attempts" in ''|*[!0-9]*) _final_drain_attempts="$_default_final_drain_attempts" ;; esac
    _drain_local_session_vm_pids "$SESSION_ID" "$_final_drain_attempts"
    _killed=$((_killed + _SESSION_DRAIN_KILLED))
fi

for _remote_job_pid in $_remote_job_pids; do
    wait "$_remote_job_pid" || _errors=$((_errors + 1))
done
for _remote_result_file in $_remote_result_files; do
    if [ ! -f "$_remote_result_file" ]; then
        _errors=$((_errors + 1))
        continue
    fi
    while read -r _remote_killed _remote_errors; do
        case "$_remote_killed" in ''|*[!0-9]*) _remote_killed=0 ;; esac
        case "$_remote_errors" in ''|*[!0-9]*) _remote_errors=0 ;; esac
        _killed=$((_killed + _remote_killed))
        _errors=$((_errors + _remote_errors))
    done < "$_remote_result_file"
done

echo "Run-scoped cleanup: $_killed cleanup target(s) processed."
[ "$_errors" -gt 0 ] && echo "  ($_errors batch errors — some VMs may have already been stopped)"

if [ "$MANIFEST_IS_TEMP" -eq 1 ]; then
    if [ -s "$_manifest_cleanup_files" ]; then
        sort -u "$_manifest_cleanup_files" | while IFS= read -r _mf; do
            [ -n "$_mf" ] && rm -f "$_mf" 2>/dev/null || true
        done
    fi
    if [ "$USING_SESSION_MANIFEST" -ne 1 ] && [ -n "$ORIGINAL_MANIFEST" ] && [ -f "$ORIGINAL_MANIFEST" ] && [ -n "$SESSION_ID" ]; then
        _manifest_tmp="${ORIGINAL_MANIFEST}.tmp.$$"
        grep -Fv "\"session_id\": \"$SESSION_ID\"" "$ORIGINAL_MANIFEST" > "$_manifest_tmp" 2>/dev/null || true
        if [ -s "$_manifest_tmp" ]; then
            mv "$_manifest_tmp" "$ORIGINAL_MANIFEST" 2>/dev/null || true
        else
            rm -f "$ORIGINAL_MANIFEST" "$_manifest_tmp" 2>/dev/null || true
        fi
    fi
elif [ -z "$MANIFEST" ]; then
    :
elif [ "$USING_SESSION_MANIFEST" -eq 1 ] || [ -z "$SESSION_ID" ]; then
    rm -f "$MANIFEST" 2>/dev/null || true
else
    _manifest_tmp="${MANIFEST}.tmp.$$"
    grep -Fv "\"session_id\": \"$SESSION_ID\"" "$MANIFEST" > "$_manifest_tmp" 2>/dev/null || true
    if [ -s "$_manifest_tmp" ]; then
        mv "$_manifest_tmp" "$MANIFEST" 2>/dev/null || true
    else
        rm -f "$MANIFEST" "$_manifest_tmp" 2>/dev/null || true
    fi
fi
