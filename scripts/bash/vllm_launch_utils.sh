#!/bin/bash

vllm_get_pgid() {
    local pid="$1"
    ps -o pgid= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true
}

vllm_pid_cmdline() {
    local pid="$1"
    tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || ps -p "$pid" -o args= 2>/dev/null || true
}

vllm_pid_is_vllm() {
    local pid="$1"
    vllm_pid_cmdline "$pid" | grep -qiE '(^|[/[:space:]])vllm([[:space:]]|$)|VLLM::'
}

vllm_pid_is_zombie() {
    local pid="$1"
    local stat=""

    stat="$(ps -o stat= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)"
    [[ "$stat" == Z* ]]
}

vllm_ssh_forward_matches_port() {
    local forward="$1"
    local port="$2"

    [[ "$forward" =~ ^[0-9]+: ]] && [ "${forward%%:*}" = "$port" ] && return 0
    [[ "$forward" =~ ^[^:]+:([0-9]+): ]] && [ "${BASH_REMATCH[1]}" = "$port" ] && return 0
    [[ "$forward" =~ ^\[[^]]+\]:([0-9]+): ]] && [ "${BASH_REMATCH[1]}" = "$port" ] && return 0
    return 1
}

vllm_pid_is_ssh_local_forward_for_port() {
    local pid="$1"
    local port="$2"
    local -a argv=()
    local cmd=""
    local arg=""
    local forward=""
    local i=0

    [ -r "/proc/$pid/cmdline" ] || return 1
    mapfile -d '' -t argv <"/proc/$pid/cmdline" 2>/dev/null || return 1
    [ "${#argv[@]}" -gt 0 ] || return 1

    cmd="$(basename "${argv[0]}")"
    [ "$cmd" = "ssh" ] || [ "$cmd" = "autossh" ] || return 1

    for ((i = 1; i < ${#argv[@]}; i++)); do
        arg="${argv[$i]}"
        forward=""
        case "$arg" in
            -L)
                i=$((i + 1))
                forward="${argv[$i]:-}"
                ;;
            -L*)
                forward="${arg#-L}"
                ;;
        esac

        if [ -n "$forward" ] && vllm_ssh_forward_matches_port "$forward" "$port"; then
            return 0
        fi
    done

    return 1
}

vllm_stop_ssh_forward_pid() {
    local pid="$1"
    local port="$2"
    local reason="${3:-port-$port}"
    local owner_uid=""

    owner_uid="$(ps -o uid= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)"
    if [ -n "$owner_uid" ] && [ "$owner_uid" != "$(id -u)" ]; then
        echo "Port $port is held by SSH tunnel pid=$pid owned by uid=$owner_uid; refusing to kill another user's tunnel."
        return 1
    fi

    echo "Stopping SSH local forward on port $port (pid=$pid, reason=$reason)..."
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 15); do
        kill -0 "$pid" 2>/dev/null || return 0
        sleep 0.2
    done

    echo "SSH local forward pid=$pid did not exit after SIGTERM; forcing SIGKILL."
    kill -KILL "$pid" 2>/dev/null || true
}

vllm_import_auto_restart_env() {
    OSWORLD_VLLM_AUTO_RESTART_ATTEMPT="${OSWORLD_VLLM_AUTO_RESTART_ATTEMPT:-${VLLM_AUTO_RESTART_ATTEMPT:-0}}"
    OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS="${OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS:-${VLLM_AUTO_RESTART_MAX_ATTEMPTS:-5}}"
    OSWORLD_VLLM_AUTO_RESTART_APPEND_LOG="${OSWORLD_VLLM_AUTO_RESTART_APPEND_LOG:-${VLLM_AUTO_RESTART_APPEND_LOG:-0}}"
    OSWORLD_VLLM_AUTO_RESTART_ON_OOM="${OSWORLD_VLLM_AUTO_RESTART_ON_OOM:-${VLLM_AUTO_RESTART_ON_OOM:-1}}"
    OSWORLD_VLLM_AUTO_RESTART_MIN_BATCH_SIZE="${OSWORLD_VLLM_AUTO_RESTART_MIN_BATCH_SIZE:-${VLLM_AUTO_RESTART_MIN_BATCH_SIZE:-}}"
    OSWORLD_VLLM_AUTO_RESTART_BATCH_PERCENT="${OSWORLD_VLLM_AUTO_RESTART_BATCH_PERCENT:-${VLLM_AUTO_RESTART_BATCH_PERCENT:-}}"
    OSWORLD_VLLM_AUTO_RESTART_MIN_MAX_BL="${OSWORLD_VLLM_AUTO_RESTART_MIN_MAX_BL:-${VLLM_AUTO_RESTART_MIN_MAX_BL:-}}"
    OSWORLD_VLLM_AUTO_RESTART_MAX_BL_PERCENT="${OSWORLD_VLLM_AUTO_RESTART_MAX_BL_PERCENT:-${VLLM_AUTO_RESTART_MAX_BL_PERCENT:-}}"
    OSWORLD_VLLM_AUTO_RESTART_MIN_KV_GB="${OSWORLD_VLLM_AUTO_RESTART_MIN_KV_GB:-${VLLM_AUTO_RESTART_MIN_KV_GB:-}}"
    OSWORLD_VLLM_AUTO_RESTART_MIN_KV_BYTES="${OSWORLD_VLLM_AUTO_RESTART_MIN_KV_BYTES:-${VLLM_AUTO_RESTART_MIN_KV_BYTES:-}}"
    OSWORLD_VLLM_AUTO_RESTART_KV_PERCENT="${OSWORLD_VLLM_AUTO_RESTART_KV_PERCENT:-${VLLM_AUTO_RESTART_KV_PERCENT:-}}"
    OSWORLD_VLLM_AUTO_RESTART_MIN_MM_GB="${OSWORLD_VLLM_AUTO_RESTART_MIN_MM_GB:-${VLLM_AUTO_RESTART_MIN_MM_GB:-}}"
    OSWORLD_VLLM_AUTO_RESTART_MM_PERCENT="${OSWORLD_VLLM_AUTO_RESTART_MM_PERCENT:-${VLLM_AUTO_RESTART_MM_PERCENT:-}}"
    OSWORLD_VLLM_AUTO_RESTART_MIN_GPU_FRAC="${OSWORLD_VLLM_AUTO_RESTART_MIN_GPU_FRAC:-${VLLM_AUTO_RESTART_MIN_GPU_FRAC:-}}"
    OSWORLD_VLLM_AUTO_RESTART_GPU_FRAC_PERCENT="${OSWORLD_VLLM_AUTO_RESTART_GPU_FRAC_PERCENT:-${VLLM_AUTO_RESTART_GPU_FRAC_PERCENT:-}}"

    export OSWORLD_VLLM_AUTO_RESTART_ATTEMPT
    export OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS
    export OSWORLD_VLLM_AUTO_RESTART_APPEND_LOG
    export OSWORLD_VLLM_AUTO_RESTART_ON_OOM
    export OSWORLD_VLLM_AUTO_RESTART_MIN_BATCH_SIZE
    export OSWORLD_VLLM_AUTO_RESTART_BATCH_PERCENT
    export OSWORLD_VLLM_AUTO_RESTART_MIN_MAX_BL
    export OSWORLD_VLLM_AUTO_RESTART_MAX_BL_PERCENT
    export OSWORLD_VLLM_AUTO_RESTART_MIN_KV_GB
    export OSWORLD_VLLM_AUTO_RESTART_MIN_KV_BYTES
    export OSWORLD_VLLM_AUTO_RESTART_KV_PERCENT
    export OSWORLD_VLLM_AUTO_RESTART_MIN_MM_GB
    export OSWORLD_VLLM_AUTO_RESTART_MM_PERCENT
    export OSWORLD_VLLM_AUTO_RESTART_MIN_GPU_FRAC
    export OSWORLD_VLLM_AUTO_RESTART_GPU_FRAC_PERCENT

    unset VLLM_AUTO_RESTART_ATTEMPT
    unset VLLM_AUTO_RESTART_MAX_ATTEMPTS
    unset VLLM_AUTO_RESTART_APPEND_LOG
    unset VLLM_AUTO_RESTART_ON_OOM
    unset VLLM_AUTO_RESTART_MIN_BATCH_SIZE
    unset VLLM_AUTO_RESTART_BATCH_PERCENT
    unset VLLM_AUTO_RESTART_MIN_MAX_BL
    unset VLLM_AUTO_RESTART_MAX_BL_PERCENT
    unset VLLM_AUTO_RESTART_MIN_KV_GB
    unset VLLM_AUTO_RESTART_MIN_KV_BYTES
    unset VLLM_AUTO_RESTART_KV_PERCENT
    unset VLLM_AUTO_RESTART_MIN_MM_GB
    unset VLLM_AUTO_RESTART_MM_PERCENT
    unset VLLM_AUTO_RESTART_MIN_GPU_FRAC
    unset VLLM_AUTO_RESTART_GPU_FRAC_PERCENT
}

vllm_rotate_log_before_truncate() {
    local log_file="$1"
    local timestamp=""
    local backup_file=""
    local suffix=1

    [ -n "$log_file" ] || return 0
    [ -s "$log_file" ] || return 0

    timestamp="$(date +%Y%m%dT%H%M%S%z 2>/dev/null || date +%s)"
    backup_file="${log_file}.${timestamp}.bak"
    while [ -e "$backup_file" ]; do
        backup_file="${log_file}.${timestamp}.${suffix}.bak"
        suffix=$((suffix + 1))
    done

    if mv "$log_file" "$backup_file"; then
        echo "Rotated previous vLLM log to: $backup_file"
    else
        echo "Warning: failed to rotate previous vLLM log before truncating: $log_file" >&2
    fi
}

vllm_env_supports() {
    local env_name="$1"

    command -v python3 >/dev/null 2>&1 || return 1
    python3 - "$env_name" <<'PY' >/dev/null 2>&1
import sys

env_name = sys.argv[1]
try:
    import vllm.envs as envs
except Exception:
    sys.exit(1)

if hasattr(envs, env_name):
    sys.exit(0)

env_variables = getattr(envs, "environment_variables", {})
if env_name in env_variables:
    sys.exit(0)

sys.exit(1)
PY
}

vllm_unset_unsupported_env() {
    local env_name="$1"

    vllm_env_supports "$env_name" && return 0
    if [ -n "${!env_name+x}" ]; then
        echo "Ignoring unsupported vLLM env var for installed vLLM: ${env_name}" >&2
        unset "$env_name"
    fi
    return 1
}

vllm_export_env_if_supported() {
    local env_name="$1"
    local default_value="$2"

    if vllm_env_supports "$env_name"; then
        export "${env_name}=${!env_name:-$default_value}"
        return 0
    fi
    vllm_unset_unsupported_env "$env_name"
}

vllm_group_has_vllm() {
    local pgid="$1"
    local pid=""
    [ -n "$pgid" ] || return 1
    for pid in $(ps -o pid= -g "$pgid" 2>/dev/null); do
        vllm_pid_is_zombie "$pid" && continue
        if vllm_pid_is_vllm "$pid"; then
            return 0
        fi
    done
    return 1
}

vllm_port_in_use() {
    local port="$1"
    if command -v ss >/dev/null 2>&1; then
        ss -ltn "sport = :$port" 2>/dev/null | awk 'NR > 1 {found = 1} END {exit !found}'
        return $?
    fi
    if command -v lsof >/dev/null 2>&1; then
        lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1
        return $?
    fi
    return 1
}

vllm_pids_on_port() {
    local port="$1"
    {
        if command -v ss >/dev/null 2>&1; then
            ss -ltnp "sport = :$port" 2>/dev/null \
                | grep -oE 'pid=[0-9]+' \
                | cut -d= -f2
        fi
        if command -v lsof >/dev/null 2>&1; then
            lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null
        fi
        if command -v fuser >/dev/null 2>&1; then
            fuser -n tcp "$port" 2>/dev/null | tr ' ' '\n'
        fi
    } | awk 'NF' | sort -u
}

vllm_require_nvidia_gpu_visibility() {
    local service="${1:-vllm}"
    local gpu_ids="${2:-}"
    local host=""
    local smi_output=""
    local smi_status=0
    local id=""
    local -a requested_gpu_ids=()

    [ "${OSWORLD_VLLM_SKIP_GPU_PREFLIGHT:-0}" = "1" ] && return 0

    host="$(hostname -s 2>/dev/null || hostname 2>/dev/null || printf 'unknown-host')"
    if ! command -v nvidia-smi >/dev/null 2>&1; then
        echo "Error: nvidia-smi is not available on $host; cannot verify local ${service} vLLM GPUs." >&2
        echo "Launch ${service} vLLM on a GPU host, or set OSWORLD_VLLM_SKIP_GPU_PREFLIGHT=1 to bypass this check." >&2
        return 1
    fi

    if smi_output="$(nvidia-smi -L 2>&1)"; then
        smi_status=0
    else
        smi_status=$?
    fi
    if [ "$smi_status" -ne 0 ] || ! printf '%s\n' "$smi_output" | grep -qE '^GPU [0-9]+:'; then
        echo "Error: No NVIDIA GPUs visible on $host for local ${service} vLLM launch." >&2
        [ -n "$gpu_ids" ] && echo "Requested GPU IDs: $gpu_ids" >&2
        if [ -n "$smi_output" ]; then
            printf '%s\n' "$smi_output" | sed 's/^/nvidia-smi -L: /' >&2
        fi
        echo "If you intended to use a remote vLLM server, keep the SSH tunnel and launch this script on the GPU host instead." >&2
        echo "Set OSWORLD_VLLM_SKIP_GPU_PREFLIGHT=1 only if GPU detection is known to be unavailable but vLLM can still use CUDA." >&2
        return 1
    fi

    [ -n "$gpu_ids" ] || return 0
    IFS=',' read -r -a requested_gpu_ids <<< "$gpu_ids"
    for id in "${requested_gpu_ids[@]}"; do
        if ! [[ "$id" =~ ^[0-9]+$ ]] || ! printf '%s\n' "$smi_output" | grep -qE "^GPU ${id}:"; then
            echo "Error: Requested GPU ID $id is not visible on $host for local ${service} vLLM launch." >&2
            echo "Visible GPUs:" >&2
            printf '%s\n' "$smi_output" | sed 's/^/  /' >&2
            return 1
        fi
    done
}

vllm_normalized_gpu_ids() {
    local gpu_ids="$1"

    printf '%s\n' "$gpu_ids" \
        | tr ',' '\n' \
        | awk '/^[0-9]+$/ {print $1}' \
        | sort -n -u
}

vllm_release_gpu_startup_locks() {
    local lock_dir=""
    local owner_pid=""

    for lock_dir in ${OSWORLD_VLLM_GPU_STARTUP_LOCK_DIRS:-}; do
        [ -d "$lock_dir" ] || continue
        owner_pid="$(cat "$lock_dir/owner.pid" 2>/dev/null || true)"
        if [ "$owner_pid" = "$$" ]; then
            rm -rf "$lock_dir"
        fi
    done
    OSWORLD_VLLM_GPU_STARTUP_LOCK_DIRS=""
    export OSWORLD_VLLM_GPU_STARTUP_LOCK_DIRS
}

vllm_gpu_startup_lock_owner_alive() {
    local lock_dir="$1"
    local owner_pid=""

    owner_pid="$(cat "$lock_dir/owner.pid" 2>/dev/null || true)"
    [[ "$owner_pid" =~ ^[0-9]+$ ]] || return 1
    kill -0 "$owner_pid" 2>/dev/null
}

vllm_acquire_gpu_startup_locks() {
    local service="${1:-vllm}"
    local gpu_ids="${2:-}"
    local lock_root="${OSWORLD_VLLM_GPU_STARTUP_LOCK_ROOT:-/tmp/osworld_vllm_gpu_startup_locks}"
    local timeout="${OSWORLD_VLLM_GPU_STARTUP_WAIT_TIMEOUT_SEC:-3600}"
    local interval="${OSWORLD_VLLM_GPU_STARTUP_WAIT_INTERVAL_SEC:-2}"
    local start_time=""
    local now=""
    local elapsed=0
    local gpu_id=""
    local lock_dir=""
    local owner_pid=""
    local owner_service=""
    local waited=0
    local -a acquired_locks=()

    [ "${OSWORLD_VLLM_GPU_STARTUP_WAIT:-1}" = "1" ] || return 0
    [ -n "$gpu_ids" ] || return 0
    [[ "$timeout" =~ ^[0-9]+$ ]] || timeout=3600

    mkdir -p "$lock_root" || return 1

    while IFS= read -r gpu_id; do
        [ -n "$gpu_id" ] || continue
        lock_dir="${lock_root}/gpu_${gpu_id}.lock"
        start_time="$(date +%s)"
        waited=0

        while ! mkdir "$lock_dir" 2>/dev/null; do
            if [ ! -d "$lock_dir" ]; then
                # mkdir failed for a reason other than "already exists"
                # (typically a lock root owned by another user). Fail loudly
                # instead of spinning forever without output.
                echo "Cannot create GPU startup lock ${lock_dir} (check permissions on ${lock_root}; set OSWORLD_VLLM_GPU_STARTUP_LOCK_ROOT or OSWORLD_VLLM_GPU_STARTUP_WAIT=0)." >&2
                vllm_release_gpu_startup_locks
                return 1
            fi
            if ! vllm_gpu_startup_lock_owner_alive "$lock_dir"; then
                rm -rf "$lock_dir"
                continue
            fi

            owner_pid="$(cat "$lock_dir/owner.pid" 2>/dev/null || true)"
            owner_service="$(cat "$lock_dir/owner.service" 2>/dev/null || true)"
            if [ "$waited" -eq 0 ]; then
                echo "GPU $gpu_id startup is locked by ${owner_service:-vllm} launcher pid=${owner_pid:-unknown}; waiting before starting ${service} vLLM..."
                waited=1
            fi

            now="$(date +%s)"
            elapsed=$((now - start_time))
            if [ "$elapsed" -ge "$timeout" ]; then
                echo "Timed out after ${timeout}s waiting for GPU $gpu_id vLLM startup lock (${lock_dir})." >&2
                vllm_release_gpu_startup_locks
                return 1
            fi
            sleep "$interval"
        done

        printf '%s\n' "$$" > "${lock_dir}/owner.pid"
        printf '%s\n' "$service" > "${lock_dir}/owner.service"
        printf '%s\n' "$gpu_id" > "${lock_dir}/gpu_id"
        date -Iseconds > "${lock_dir}/started_at"
        vllm_pid_cmdline "$$" > "${lock_dir}/owner.cmdline"
        acquired_locks+=("$lock_dir")
        OSWORLD_VLLM_GPU_STARTUP_LOCK_DIRS="${OSWORLD_VLLM_GPU_STARTUP_LOCK_DIRS:-} $lock_dir"
        export OSWORLD_VLLM_GPU_STARTUP_LOCK_DIRS
    done < <(vllm_normalized_gpu_ids "$gpu_ids")

    if [ "${#acquired_locks[@]}" -gt 0 ]; then
        trap 'vllm_release_gpu_startup_locks' EXIT
    fi
}

vllm_service_http_ready() {
    local port="$1"
    local timeout="${OSWORLD_VLLM_GPU_STARTUP_READY_PROBE_TIMEOUT_SEC:-2}"

    command -v curl >/dev/null 2>&1 || return 1
    curl -fsS --connect-timeout 1 --max-time "$timeout" \
        "http://127.0.0.1:${port}/v1/models" >/dev/null 2>&1
}

vllm_service_model_id() {
    local port="$1"
    local timeout="${OSWORLD_VLLM_GPU_STARTUP_READY_PROBE_TIMEOUT_SEC:-2}"
    local models_json=""
    local id_pattern='"id"[[:space:]]*:[[:space:]]*"([^"]+)"'

    command -v curl >/dev/null 2>&1 || return 1
    models_json="$(
        curl -fsS --connect-timeout 1 --max-time "$timeout" \
            "http://127.0.0.1:${port}/v1/models"
    )" || return 1
    [[ "$models_json" =~ $id_pattern ]] || return 1
    printf '%s\n' "${BASH_REMATCH[1]}"
}

vllm_qwen3_vl_dummy_profile_json() {
    # Default 4096x4096 profiling compiles only Triton's 16-divisible H/W
    # specialization. 4064x4064 keeps 98.4% of max feature area while compiling
    # the non-divisible specialization used by GTA1's 1920x1088 screen grid.
    printf '%s\n' \
        "${OSWORLD_VLLM_QWEN3_VL_DUMMY_PROFILE:-{\"image\":{\"width\":4064,\"height\":4064}}}"
}

vllm_warmup_qwen3_vl() {
    local port="$1"
    local service="${2:-vllm}"
    local timeout="${OSWORLD_VLLM_QWEN3_VL_WARMUP_TIMEOUT_SEC:-300}"
    local model=""
    local model_lower=""
    local content='{"type":"text","text":"Reply with OK."}'
    local payload=""
    # 64x64 becomes a 4x4 Qwen3-VL patch grid: same non-divisible H/W
    # Triton specialization as GTA1's 68x120 processed screen grid.
    local warmup_image="iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAATUlEQVR42u3PQQ0AAAgEIDX5RTeFDzdoQCepz6aeExAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQELi3oiwCAJt186UAAAAASUVORK5CYII="

    [ "${OSWORLD_VLLM_QWEN3_VL_WARMUP:-1}" = "1" ] || return 0
    [[ "$timeout" =~ ^[0-9]+$ ]] || timeout=300
    model="$(vllm_service_model_id "$port")" || return 1
    model_lower="${model,,}"
    case "$model_lower" in
        *qwen3-vl* | *qwen3_vl* | *qwen3vl*) ;;
        *) return 0 ;;
    esac

    content+=',{"type":"image_url","image_url":{"url":"data:image/png;base64,'"$warmup_image"'"}}'
    printf -v payload \
        '{"model":"%s","messages":[{"role":"user","content":[%s]}],"max_tokens":1,"temperature":0}' \
        "$model" "$content"

    echo "Warming ${service} Qwen3-VL image kernels before releasing startup lock..."
    curl -fsS --connect-timeout 2 --max-time "$timeout" \
        -H 'Content-Type: application/json' \
        --data-binary "$payload" \
        "http://127.0.0.1:${port}/v1/chat/completions" >/dev/null
}

vllm_wait_for_startup_then_release_gpu_locks() {
    local pid="$1"
    local port="$2"
    local service="${3:-vllm}"
    local timeout="${OSWORLD_VLLM_GPU_STARTUP_READY_TIMEOUT_SEC:-3600}"
    # Poll quickly so retried workload requests cannot beat intentional warmup.
    local interval="${OSWORLD_VLLM_GPU_STARTUP_READY_INTERVAL_SEC:-0.1}"
    local start_time=""
    local now=""
    local elapsed=0

    [ -n "${OSWORLD_VLLM_GPU_STARTUP_LOCK_DIRS:-}" ] || return 0
    [[ "$timeout" =~ ^[0-9]+$ ]] || timeout=3600
    start_time="$(date +%s)"

    while kill -0 "$pid" 2>/dev/null; do
        if vllm_service_http_ready "$port"; then
            if ! vllm_warmup_qwen3_vl "$port" "$service"; then
                echo "Warning: ${service} Qwen3-VL image-kernel warmup failed; runtime inference may still JIT compile." >&2
            fi
            vllm_release_gpu_startup_locks
            return 0
        fi

        now="$(date +%s)"
        elapsed=$((now - start_time))
        if [ "$elapsed" -ge "$timeout" ]; then
            echo "Warning: releasing ${service} GPU startup lock after ${timeout}s; vLLM pid=$pid is still running but port $port is not ready." >&2
            vllm_release_gpu_startup_locks
            return 0
        fi
        sleep "$interval"
    done

    echo "${service} vLLM pid=$pid exited before port $port became ready; releasing GPU startup lock."
    vllm_release_gpu_startup_locks
}

vllm_stop_pid_or_group() {
    local service="$1"
    local pid="${2:-}"
    local pgid="${3:-}"
    local reason="${4:-stop}"
    local self_pgid=""
    local target="pid"

    if [ -z "$pgid" ] && [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        pgid="$(vllm_get_pgid "$pid")"
    fi
    self_pgid="$(vllm_get_pgid "$$")"

    if [ -n "$pgid" ] && [ "$pgid" != "$self_pgid" ] && vllm_group_has_vllm "$pgid"; then
        target="group"
        echo "Stopping $service vLLM process group (pgid=$pgid, pid=${pid:-unknown}, reason=$reason)..."
        kill -TERM -- "-$pgid" 2>/dev/null || true
    elif [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && vllm_pid_is_vllm "$pid"; then
        echo "Stopping $service vLLM process (pid=$pid, reason=$reason)..."
        kill -TERM "$pid" 2>/dev/null || true
    else
        return 0
    fi

    for _ in $(seq 1 25); do
        if [ "$target" = "group" ]; then
            vllm_group_has_vllm "$pgid" || return 0
        else
            kill -0 "$pid" 2>/dev/null || return 0
            vllm_pid_is_zombie "$pid" && return 0
        fi
        sleep 0.2
    done

    echo "$service vLLM did not exit after SIGTERM; forcing SIGKILL."
    if [ "$target" = "group" ]; then
        kill -KILL -- "-$pgid" 2>/dev/null || true
    else
        kill -KILL "$pid" 2>/dev/null || true
    fi
}

vllm_stop_from_pid_file() {
    local service="$1"
    local pid_file="$2"
    local pgid_file="$3"
    local reason="${4:-stop}"
    local pid=""
    local pgid=""

    [ -n "$pgid_file" ] || pgid_file="${pid_file%.pid}.pgid"

    if [ -f "$pid_file" ]; then
        pid="$(cat "$pid_file" 2>/dev/null || true)"
    fi
    if [ -f "$pgid_file" ]; then
        pgid="$(cat "$pgid_file" 2>/dev/null || true)"
    fi

    if [ -n "$pid" ] || [ -n "$pgid" ]; then
        vllm_stop_pid_or_group "$service" "$pid" "$pgid" "$reason"
    fi
    rm -f "$pid_file" "$pgid_file"
}

vllm_prepare_port_for_launch() {
    local service="$1"
    local port="$2"
    local pid_file="$3"
    local pgid_file="$4"
    local pid=""
    local tracked_pid=""
    local tracked_pgid=""

    if [ -n "$pid_file" ] && [ -f "$pid_file" ]; then
        tracked_pid="$(cat "$pid_file" 2>/dev/null || true)"
    fi
    if [ -n "$pgid_file" ] && [ -f "$pgid_file" ]; then
        tracked_pgid="$(cat "$pgid_file" 2>/dev/null || true)"
    fi

    if { [ -n "$tracked_pgid" ] && vllm_group_has_vllm "$tracked_pgid"; } ||
        { [ -n "$tracked_pid" ] && ! vllm_pid_is_zombie "$tracked_pid" &&
            kill -0 "$tracked_pid" 2>/dev/null && vllm_pid_is_vllm "$tracked_pid"; }; then
        echo "Error: Refusing to start $service vLLM on port $port: an existing vLLM process is still running (pid=${tracked_pid:-unknown}, pgid=${tracked_pgid:-unknown})." >&2
        echo "Stop the existing server explicitly or choose a different --port." >&2
        return 1
    fi

    # Only stale ownership files are safe to remove. A live tracked vLLM above
    # must never be treated as an implicit request to replace that server.
    [ -n "$pid_file" ] && rm -f "$pid_file"
    [ -n "$pgid_file" ] && rm -f "$pgid_file"

    for pid in $(vllm_pids_on_port "$port"); do
        if vllm_pid_is_vllm "$pid"; then
            echo "Error: Refusing to start $service vLLM: port $port is already occupied by vLLM pid=$pid." >&2
            echo "Stop the existing server explicitly or choose a different --port." >&2
            return 1
        elif vllm_pid_is_ssh_local_forward_for_port "$pid" "$port"; then
            if [ "${OSWORLD_VLLM_REPLACE_SSH_TUNNEL_ON_PORT:-1}" = "1" ]; then
                echo "Port $port is occupied by an SSH local forward pid=$pid; replacing it before local $service vLLM launch."
                vllm_stop_ssh_forward_pid "$pid" "$port" "port-$port"
            else
                echo "Port $port is held by SSH local forward pid=$pid; set OSWORLD_VLLM_REPLACE_SSH_TUNNEL_ON_PORT=1 to replace it."
                ps -p "$pid" -o pid,cmd 2>/dev/null || true
                return 1
            fi
        else
            echo "Port $port is held by non-vLLM pid=$pid; refusing to kill it."
            ps -p "$pid" -o pid,cmd 2>/dev/null || true
            return 1
        fi
    done

    if vllm_port_in_use "$port"; then
        echo "Error: Refusing to start $service vLLM: port $port is occupied by another listener." >&2
        ss -ltnp "sport = :$port" 2>/dev/null || true
        return 1
    fi
}

vllm_should_restart_after_exit() {
    local log_file="$1"
    local exit_code="${2:-}"
    local start_offset="${3:-0}"
    local file_size=0
    local recent_log=""

    [ "${OSWORLD_VLLM_AUTO_RESTART_ON_OOM:-${VLLM_AUTO_RESTART_ON_OOM:-1}}" = "1" ] || return 1

    if [ "$exit_code" = "137" ] || [ "$exit_code" = "9" ]; then
        return 0
    fi

    [ -f "$log_file" ] || return 1
    file_size="$(wc -c <"$log_file" 2>/dev/null || echo 0)"
    if [ "${start_offset:-0}" -gt 0 ] && [ "$file_size" -gt "$start_offset" ]; then
        recent_log="$(tail -c +"$((start_offset + 1))" "$log_file" 2>/dev/null | tail -n 200)"
    else
        recent_log="$(tail -n 200 "$log_file" 2>/dev/null || true)"
    fi

    printf '%s\n' "$recent_log" | grep -qiE \
        'EngineCore died unexpectedly|EngineDeadError|out of memory|oom-kill|Killed process|exited via SIGKILL'
}

vllm_print_restart_diagnostics() {
    local service="${1:-vllm}"
    local log_file="${2:-}"
    local exit_code="${3:-}"
    local start_offset="${4:-0}"
    local vllm_pid="${5:-}"
    local vllm_pgid="${6:-}"
    local gpu_ids="${7:-}"
    local file_size=0
    local recent_log=""
    local cgroup_root="${OSWORLD_VLLM_DIAG_CGROUP_ROOT:-/sys/fs/cgroup}"
    local cgroup_path="${OSWORLD_VLLM_DIAG_CGROUP_PATH:-}"
    local cgroup_parent=""
    local cgroup_dir=""
    local cgroup_label=""
    local cgroup_file=""
    local meminfo=""
    local kernel_lines=""
    local gpu_summary=""
    local gpu_processes=""

    [ "${OSWORLD_VLLM_RESTART_DIAGNOSTICS:-1}" = "1" ] || return 0

    echo "----- ${service} vLLM restart diagnostics -----"
    echo "time=$(date -Iseconds 2>/dev/null || date)"
    echo "host=$(hostname -s 2>/dev/null || hostname 2>/dev/null || echo unknown)"
    echo "exit_code=${exit_code:-unknown} pid=${vllm_pid:-unknown} pgid=${vllm_pgid:-unknown} gpu_ids=${gpu_ids:-unknown}"
    [ -n "$log_file" ] && echo "log_file=$log_file start_offset=${start_offset:-0}"

    if [ -f "$log_file" ]; then
        file_size="$(wc -c <"$log_file" 2>/dev/null || echo 0)"
        if [[ "${start_offset:-0}" =~ ^[0-9]+$ ]] && [ "$start_offset" -gt 0 ] && [ "$file_size" -gt "$start_offset" ]; then
            recent_log="$(
                tail -c +"$((start_offset + 1))" "$log_file" 2>/dev/null \
                    | grep -Ei 'EngineDead|EngineCore died|out of memory|oom|Killed process|SIGKILL|Traceback|RuntimeError|AssertionError|CUDA|NVRM|Xid' \
                    | tail -n 40 || true
            )"
        else
            recent_log="$(
                tail -n 300 "$log_file" 2>/dev/null \
                    | grep -Ei 'EngineDead|EngineCore died|out of memory|oom|Killed process|SIGKILL|Traceback|RuntimeError|AssertionError|CUDA|NVRM|Xid' \
                    | tail -n 40 || true
            )"
        fi
        if [ -n "$recent_log" ]; then
            echo "recent vLLM trigger lines:"
            printf '%s\n' "$recent_log" | sed 's/^/  /'
        else
            echo "recent vLLM trigger lines: none found in current launch window"
        fi
    fi

    if [ -z "$cgroup_path" ] && [ -r "/proc/$$/cgroup" ]; then
        cgroup_path="$(sed -n 's/^0:://p' "/proc/$$/cgroup" 2>/dev/null | tail -n 1 || true)"
    fi
    if [ -n "$cgroup_path" ]; then
        echo "cgroup memory snapshot:"
        for cgroup_label in "$cgroup_path" "$(dirname "$cgroup_path" 2>/dev/null || true)"; do
            [ -n "$cgroup_label" ] || continue
            [ "$cgroup_label" = "." ] && continue
            [ "$cgroup_label" = "$cgroup_parent" ] && continue
            cgroup_parent="$cgroup_label"
            cgroup_dir="${cgroup_root%/}${cgroup_label}"
            [ -d "$cgroup_dir" ] || continue
            echo "  cgroup=$cgroup_label"
            for cgroup_file in memory.current memory.max memory.high memory.peak memory.events memory.swap.current pids.current pids.max; do
                if [ -r "$cgroup_dir/$cgroup_file" ]; then
                    echo "    $cgroup_file:"
                    sed 's/^/      /' "$cgroup_dir/$cgroup_file" 2>/dev/null || true
                fi
            done
        done
    else
        echo "cgroup memory snapshot: unavailable"
    fi

    if command -v free >/dev/null 2>&1; then
        echo "host memory:"
        free -h 2>/dev/null | sed 's/^/  /' || true
    elif [ -r /proc/meminfo ]; then
        meminfo="$(grep -E '^(MemTotal|MemAvailable|SwapTotal|SwapFree|CommitLimit|Committed_AS):' /proc/meminfo 2>/dev/null || true)"
        if [ -n "$meminfo" ]; then
            echo "host memory:"
            printf '%s\n' "$meminfo" | sed 's/^/  /'
        fi
    fi

    if command -v dmesg >/dev/null 2>&1; then
        kernel_lines="$(
            dmesg -T 2>/dev/null \
                | grep -Ei 'oom-kill|out of memory|memory cgroup|killed process|VLLM::EngineCor|vllm|python|qemu|NVRM|Xid|cuda' \
                | tail -n 40 || true
        )"
        if [ -n "$kernel_lines" ]; then
            echo "recent kernel OOM/GPU lines:"
            printf '%s\n' "$kernel_lines" | sed 's/^/  /'
        else
            echo "recent kernel OOM/GPU lines: none found or dmesg unavailable"
        fi
    fi

    if command -v nvidia-smi >/dev/null 2>&1; then
        gpu_summary="$(
            nvidia-smi --query-gpu=index,name,memory.used,memory.total,utilization.gpu \
                --format=csv,noheader,nounits 2>/dev/null || true
        )"
        if [ -n "$gpu_summary" ]; then
            echo "GPU memory summary: index, name, used MiB, total MiB, util pct"
            printf '%s\n' "$gpu_summary" | sed 's/^/  /'
        fi
        gpu_processes="$(
            nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory \
                --format=csv,noheader,nounits 2>/dev/null || true
        )"
        if [ -n "$gpu_processes" ]; then
            echo "GPU compute processes: gpu_uuid, pid, process, used MiB"
            printf '%s\n' "$gpu_processes" | sed 's/^/  /'
        else
            echo "GPU compute processes: none reported or unavailable"
        fi
    fi

    echo "----- end ${service} vLLM restart diagnostics -----"
    return 0
}

vllm_log_has_mm_cache_assertion() {
    local log_file="$1"
    local start_offset="${2:-0}"
    local file_size=0

    [ -f "$log_file" ] || return 1
    [[ "$start_offset" =~ ^[0-9]+$ ]] || start_offset=0

    file_size="$(wc -c <"$log_file" 2>/dev/null || echo 0)"
    if [ "$start_offset" -gt 0 ] && [ "$file_size" -gt "$start_offset" ]; then
        tail -c +"$((start_offset + 1))" "$log_file" 2>/dev/null \
            | grep -Fq "Expected a cached item for mm_hash"
    else
        grep -Fq "Expected a cached item for mm_hash" "$log_file"
    fi
}

vllm_watch_mm_cache_assertion() {
    local log_file="$1"
    local start_offset="${2:-0}"
    local pid_file="$3"
    local pgid_file="$4"
    local service="${5:-vllm}"
    local marker_file="${6:-}"
    local interval="${OSWORLD_VLLM_MM_CACHE_WATCH_INTERVAL_SEC:-1}"

    while true; do
        if vllm_log_has_mm_cache_assertion "$log_file" "$start_offset"; then
            [ -n "$marker_file" ] && : > "$marker_file"
            echo "${service} vLLM hit multimodal cache assertion; stopping server so launcher can restart with MM processor cache disabled."
            vllm_stop_from_pid_file "$service" "$pid_file" "$pgid_file" "mm-cache-assertion"
            return 0
        fi
        sleep "$interval"
    done
}

vllm_scale_int_down() {
    local value="$1"
    local min_value="$2"
    local percent="${3:-75}"
    local scaled=0

    if ! [[ "$value" =~ ^[0-9]+$ ]] || ! [[ "$min_value" =~ ^[0-9]+$ ]] || ! [[ "$percent" =~ ^[0-9]+$ ]]; then
        printf '%s\n' "$value"
        return 0
    fi

    scaled=$(( value * percent / 100 ))
    if [ "$scaled" -ge "$value" ] && [ "$value" -gt "$min_value" ]; then
        scaled=$(( value - 1 ))
    fi
    if [ "$scaled" -lt "$min_value" ]; then
        scaled="$min_value"
    fi
    printf '%s\n' "$scaled"
}

vllm_scale_number_down() {
    local value="$1"
    local min_value="$2"
    local percent="${3:-80}"

    awk -v value="$value" -v min_value="$min_value" -v percent="$percent" '
        BEGIN {
            if (value <= 0 || min_value < 0 || percent <= 0) {
                print value
                exit
            }
            scaled = value * percent / 100.0
            if (scaled >= value && value > min_value) {
                scaled = value - 0.01
            }
            if (scaled < min_value) {
                scaled = min_value
            }
            if (scaled == int(scaled)) {
                printf "%d\n", scaled
            } else {
                printf "%.2f\n", scaled
            }
        }'
}

vllm_downscale_int_var() {
    local var_name="$1"
    local min_value="$2"
    local percent="${3:-75}"
    local label="${4:-$1}"
    local old_value="${!var_name:-}"
    local new_value=""

    [ -n "$old_value" ] || return 0
    new_value="$(vllm_scale_int_down "$old_value" "$min_value" "$percent")"
    if [ "$new_value" != "$old_value" ]; then
        printf -v "$var_name" '%s' "$new_value"
        echo "Auto-restart downscale: ${label} ${old_value} -> ${new_value}"
    fi
}

vllm_downscale_number_var() {
    local var_name="$1"
    local min_value="$2"
    local percent="${3:-80}"
    local label="${4:-$1}"
    local old_value="${!var_name:-}"
    local new_value=""

    [ -n "$old_value" ] || return 0
    new_value="$(vllm_scale_number_down "$old_value" "$min_value" "$percent")"
    if [ "$new_value" != "$old_value" ]; then
        printf -v "$var_name" '%s' "$new_value"
        echo "Auto-restart downscale: ${label} ${old_value} -> ${new_value}"
    fi
}

vllm_hf_home_has_repo_snapshot() {
    local hf_home="$1"
    local repo_id="$2"
    local repo_cache_dir="models--${repo_id//\//--}"
    local repo_dir="${hf_home}/hub/${repo_cache_dir}"
    local revision=""

    [ -n "$hf_home" ] || return 1
    [ -f "${repo_dir}/refs/main" ] || return 1
    revision="$(cat "${repo_dir}/refs/main" 2>/dev/null || true)"
    [ -n "$revision" ] || return 1
    [ -d "${repo_dir}/snapshots/${revision}" ] || return 1
    [ -e "${repo_dir}/snapshots/${revision}/config.json" ] || return 1
}

vllm_configure_hf_home() {
    local repo_id="$1"
    local service="${2:-vllm}"
    local local_hf_home="${OSWORLD_LOCAL_HF_HOME:-/tmp/hf_cache_${USER}}"
    local fallback_hf_home="${OSWORLD_NFS_HF_HOME:-/path/to/workspace/.cache/huggingface}"
    local requested_hf_home="${HF_HOME:-}"
    local repo_cache_dir="models--${repo_id//\//--}"

    if [ -z "$repo_id" ]; then
        echo "Error: ${service} model ID is empty; cannot configure HF cache."
        return 1
    fi

    if [[ "$repo_id" == /* || "$repo_id" == ./* || "$repo_id" == ../* ]]; then
        echo "HF cache: ${service} model is a local path (${repo_id}); leaving HF_HOME=${HF_HOME:-unset}"
        return 0
    fi

    if vllm_hf_home_has_repo_snapshot "$local_hf_home" "$repo_id"; then
        export HF_HOME="$local_hf_home"
        echo "HF cache: ${service} using local cache $HF_HOME"
        return 0
    fi

    if [ -n "$requested_hf_home" ] && vllm_hf_home_has_repo_snapshot "$requested_hf_home" "$repo_id"; then
        export HF_HOME="$requested_hf_home"
        echo "HF cache: ${service} using configured cache $HF_HOME"
        return 0
    fi

    if vllm_hf_home_has_repo_snapshot "$fallback_hf_home" "$repo_id"; then
        export HF_HOME="$fallback_hf_home"
        echo "HF cache: ${service} local cache missing ${repo_cache_dir}; using fallback $HF_HOME"
        echo "HF cache: copy ${fallback_hf_home}/hub/${repo_cache_dir} to ${local_hf_home}/hub/ for faster future starts."
        return 0
    fi

    export HF_HOME="${requested_hf_home:-$local_hf_home}"
    if [ "${HF_HUB_OFFLINE:-0}" = "1" ]; then
        echo "Error: HF_HUB_OFFLINE=1 but ${repo_id} is not cached in:"
        echo "  - ${local_hf_home}"
        [ -z "$requested_hf_home" ] || echo "  - ${requested_hf_home}"
        echo "  - ${fallback_hf_home}"
        echo "Seed one cache or rerun with HF_HUB_OFFLINE=0 to allow Hugging Face download."
        return 1
    fi

    echo "HF cache: ${service} ${repo_id} not cached locally; online lookup/download allowed via HF_HOME=$HF_HOME"
}
