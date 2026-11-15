# Cgroup memory headroom probe for the GT-rollout preflight in run_gta.sh.
# Kept in its own sourceable file so tests can run the exact production
# logic against fixture cgroup trees.

# _gt_preflight_cgroup_memory [cgfs_root] [cgroup_proc_file]
#
# Walk up from the caller's cgroup to the nearest ancestor with a numeric
# memory.max. Prints "max|current|max_src" ("" fields when not found).
# memory.current is taken from the deepest cgroup that exposes it, minus
# reclaimable page cache (inactive_file) and reclaimable slab: those are
# charged to the cgroup but the kernel gives them back under pressure, so
# counting them as used fails launches that fit (qcow2 churn left 330+ GB
# of cache in the job cgroup, 2026-04-06). active_file is still counted —
# reclaiming it needs real pressure, keep it as safety margin.
_gt_preflight_cgroup_memory() {
    local cgfs_root="${1:-/sys/fs/cgroup}"
    local cg_file="${2:-/proc/self/cgroup}"
    local cg_path scope cur max max_src raw_max parent cur_scope reclaimable
    cg_path=$(awk -F: '{print $3}' "$cg_file" 2>/dev/null | head -1)
    scope="${cgfs_root}${cg_path}"
    cur=""
    max=""
    max_src=""
    cur_scope=""
    # Walk up to find a numeric job-level memory.max. Some Slurm layouts
    # leave memory.max=max at the task cgroup and expose the requested cap
    # only via SLURM_MEM_PER_NODE (handled by the caller).
    while [ -n "$scope" ] && [[ "$scope" == ${cgfs_root}* ]]; do
        if [ -z "$cur" ] && [ -f "$scope/memory.current" ]; then
            cur=$(cat "$scope/memory.current" 2>/dev/null || true)
            cur_scope="$scope"
        fi
        if [ -f "$scope/memory.max" ]; then
            raw_max=$(cat "$scope/memory.max" 2>/dev/null || true)
            if [ "$raw_max" != "max" ] && [ -n "$raw_max" ]; then
                max="$raw_max"
                max_src="$scope"
                break
            fi
        fi
        parent=$(dirname "$scope")
        [ "$parent" = "$scope" ] && break
        scope="$parent"
    done
    while [ -z "$cur" ] && [ -n "$scope" ] && [ ! "$scope" = "/" ]; do
        scope=$(dirname "$scope")
        if [ -f "$scope/memory.current" ]; then
            cur=$(cat "$scope/memory.current" 2>/dev/null || true)
            cur_scope="$scope"
        fi
    done
    if [[ "$cur" =~ ^[0-9]+$ ]] && [ -n "$cur_scope" ] && [ -f "$cur_scope/memory.stat" ]; then
        reclaimable=$(awk '/^inactive_file /{a=$2} /^slab_reclaimable /{b=$2} END{printf "%.0f", a+b+0}' \
            "$cur_scope/memory.stat" 2>/dev/null || echo 0)
        if [[ "$reclaimable" =~ ^[0-9]+$ ]] && [ "$reclaimable" -gt 0 ]; then
            if [ "$reclaimable" -ge "$cur" ]; then
                cur=0
            else
                cur=$((cur - reclaimable))
            fi
        fi
    fi
    printf '%s|%s|%s\n' "$max" "$cur" "$max_src"
}

# _gt_preflight_filesystem_memory PATH PYTHON_BIN
#
# Print "total|used|available|path" in bytes for the filesystem containing
# PATH.  statvfs avoids parsing human-readable `df` output and reports the
# space available to the current user, which is the relevant tmpfs limit.
_gt_preflight_filesystem_memory() {
    local path="${1:-/dev/shm}"
    local python_bin="${2:-python3}"
    "$python_bin" - "$path" <<'PY'
import os
import sys
from pathlib import Path

path = Path(sys.argv[1])
stat = os.statvfs(path)
block_size = stat.f_frsize or stat.f_bsize
total = block_size * stat.f_blocks
free = block_size * stat.f_bfree
available = block_size * stat.f_bavail
print(f"{total}|{total - free}|{available}|{path}")
PY
}

# _gt_preflight_cleanup_local_orphans PROJECT_ROOT PYTHON_BIN
#
# Reuse the provider's conservative orphan verifier before measuring final
# headroom.  It only removes instance-{timestamp}-{pid} directories older than
# the grace period whose owner PID is confirmed dead and which no live local
# process references. Cleanup is limited to the memory-backed local roots used
# by GT parallel rollout.
_gt_preflight_cleanup_local_orphans() {
    local project_root="$1"
    local python_bin="$2"
    PYTHONPATH="$project_root${PYTHONPATH:+:$PYTHONPATH}" \
        "$python_bin" - <<'PY'
import os
from pathlib import Path

from desktop_env.providers.singularity.orphan_cleanup import (
    _qmp_vmstate_sweep_root,
    _sweep_orphaned_instance_dirs,
)

roots = []
overlay_base = os.environ.get("SINGULARITY_LOCAL_OVERLAY_BASE", "").strip()
if overlay_base:
    base = Path(overlay_base)
    roots.extend((base / "storage", base / "overlays"))

qmp_root = _qmp_vmstate_sweep_root()
if qmp_root is not None:
    roots.append(qmp_root)

# Preserve order while avoiding duplicate scans when paths are configured to
# the same root.
unique_roots = []
seen = set()
for root in roots:
    key = str(root)
    if key not in seen:
        seen.add(key)
        unique_roots.append(root)

print(_sweep_orphaned_instance_dirs(*unique_roots))
PY
}

# _gt_preflight_is_local_host HOST
#
# Return success when HOST resolves to the machine running this shell. Host
# specs use "local" in normal runs, but accepting hostname aliases prevents
# one physical host from being probed twice.
_gt_preflight_is_local_host() {
    local host="${1:-local}" host_lower host_short host_fqdn
    host_lower=$(printf '%s' "$host" | tr '[:upper:]' '[:lower:]')
    case "$host_lower" in
        ""|local|localhost|127.0.0.1) return 0 ;;
    esac
    host_short=$(hostname -s 2>/dev/null || hostname 2>/dev/null || true)
    host_fqdn=$(hostname -f 2>/dev/null || hostname 2>/dev/null || true)
    [ "$host_lower" = "$(printf '%s' "$host_short" | tr '[:upper:]' '[:lower:]')" ] || \
        [ "$host_lower" = "$(printf '%s' "$host_fqdn" | tr '[:upper:]' '[:lower:]')" ]
}

# _gt_preflight_capture_snapshot PROJECT_ROOT PYTHON_BIN CLEANUP_NEEDED
#
# Capture one host's post-cleanup cgroup and /dev/shm state. Output is a
# pipe-delimited record consumed by run_gta.sh:
# cleanup_status|removed|max_before|cur_before|shm_avail_before|max|cur|max_src|shm_avail|shm_src|root_avail
# root_avail: free bytes of the OSWORLD_QMP_VMSTATE_ROOT filesystem (empty
# when unset); the reflink image is smaller than the /dev/shm it lives in.
_gt_preflight_capture_snapshot() {
    local project_root="$1" python_bin="$2" cleanup_needed="${3:-0}"
    local root_avail=""
    local max_before cur_before max_src_before
    local shm_total_before shm_used_before shm_avail_before shm_src_before
    local max cur max_src shm_total shm_used shm_avail shm_src
    local cleanup_status="skipped" cleanup_removed=0 cleanup_output
    local mem_total_kb mem_avail_kb

    IFS='|' read -r max_before cur_before max_src_before <<<"$(_gt_preflight_cgroup_memory)"
    IFS='|' read -r shm_total_before shm_used_before shm_avail_before shm_src_before \
        <<<"$(_gt_preflight_filesystem_memory /dev/shm "$python_bin" 2>/dev/null || true)"

    if [ "$cleanup_needed" = "1" ]; then
        if cleanup_output="$(_gt_preflight_cleanup_local_orphans "$project_root" "$python_bin")"; then
            if [[ "$cleanup_output" =~ ^[0-9]+$ ]]; then
                cleanup_status="ok"
                cleanup_removed="$cleanup_output"
            else
                cleanup_status="invalid"
            fi
        else
            cleanup_status="failed"
        fi
    fi

    IFS='|' read -r max cur max_src <<<"$(_gt_preflight_cgroup_memory)"
    IFS='|' read -r shm_total shm_used shm_avail shm_src \
        <<<"$(_gt_preflight_filesystem_memory /dev/shm "$python_bin" 2>/dev/null || true)"
    if [ -n "${OSWORLD_QMP_VMSTATE_ROOT:-}" ]; then
        root_avail=$(_gt_preflight_filesystem_memory "$OSWORLD_QMP_VMSTATE_ROOT" "$python_bin" 2>/dev/null | cut -d'|' -f3 || true)
    fi

    if [ -z "$max" ] && [ -n "${SLURM_MEM_PER_NODE:-}" ]; then
        max=$((SLURM_MEM_PER_NODE * 1024 * 1024))
        max_src="SLURM_MEM_PER_NODE"
    fi
    if [ -z "$max" ]; then
        # No numeric cgroup cap. MemAvailable includes pressure from every user
        # and is safer than pairing host total with this SSH/process cgroup.
        mem_total_kb=$(awk '/^MemTotal:/{print $2}' /proc/meminfo 2>/dev/null || true)
        mem_avail_kb=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo 2>/dev/null || true)
        if [ -n "$mem_total_kb" ] && [ -n "$mem_avail_kb" ]; then
            max=$((mem_total_kb * 1024))
            cur=$(((mem_total_kb - mem_avail_kb) * 1024))
            max_src="/proc/meminfo MemAvailable"
        fi
    fi

    printf '%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s\n' \
        "$cleanup_status" "$cleanup_removed" "$max_before" "$cur_before" \
        "$shm_avail_before" "$max" "$cur" "$max_src" "$shm_avail" "$shm_src" \
        "$root_avail"
}

# _gt_preflight_capture_host_snapshot HOST PROJECT_ROOT PYTHON_BIN CLEANUP_NEEDED
#
# Run the exact same snapshot code locally or through bounded, non-interactive
# SSH. Remote probe failure is returned to the caller; GT rollout must not
# silently launch onto a host whose memory was never checked.
_gt_preflight_capture_host_snapshot() {
    local host="${1:-local}" project_root="$2" python_bin="$3" cleanup_needed="${4:-0}"
    if _gt_preflight_is_local_host "$host"; then
        _gt_preflight_capture_snapshot "$project_root" "$python_bin" "$cleanup_needed"
        return
    fi

    local helper_path="$project_root/scripts/bash/gt_preflight_memory.sh"
    local remote_body remote_command timeout_s
    printf -v remote_body \
        'source %q && SINGULARITY_LOCAL_OVERLAY_BASE=%q OSWORLD_QMP_VMSTATE_SHM=%q OSWORLD_QMP_VMSTATE_DIR=%q OSWORLD_QMP_VMSTATE_ROOT=%q SINGULARITY_ORPHAN_GRACE_SEC=%q _gt_preflight_capture_snapshot %q %q %q' \
        "$helper_path" "${SINGULARITY_LOCAL_OVERLAY_BASE:-}" \
        "${OSWORLD_QMP_VMSTATE_SHM:-0}" "${OSWORLD_QMP_VMSTATE_DIR:-}" \
        "${OSWORLD_QMP_VMSTATE_ROOT:-}" \
        "${SINGULARITY_ORPHAN_GRACE_SEC:-300}" "$project_root" "$python_bin" \
        "$cleanup_needed"
    printf -v remote_command 'bash -c %q' "$remote_body"
    timeout_s="${OSWORLD_GT_PREFLIGHT_REMOTE_TIMEOUT_S:-90}"

    local -a ssh_command=(
        ssh
        -o BatchMode=yes
        -o ConnectTimeout="${OSWORLD_GT_PREFLIGHT_SSH_CONNECT_TIMEOUT_S:-10}"
        -o ConnectionAttempts=1
        -o ServerAliveInterval=5
        -o ServerAliveCountMax=2
        "$host"
        "$remote_command"
    )
    if command -v timeout >/dev/null 2>&1; then
        timeout "$timeout_s" "${ssh_command[@]}"
    else
        "${ssh_command[@]}"
    fi
}
