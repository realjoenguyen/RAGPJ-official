#!/bin/bash
# Convenience script to run GTA1 evaluation
#
# Compatibility entrypoint for OSWorld GTA1 runs. New dataset-aware one-run
# launches should use scripts/bash/run_eval.sh; this wrapper remains for
# existing batch command lists and older docs. Set DATASET=ScienceBoard to
# route default result dir / task manifest to the ScienceBoard benchmark
# (and pass --dataset scienceboard to Python unless --dataset is given).
# Unused EBS: set CLEANUP_ORPHANED_EBS=1 in .env to delete unattached volumes after each run (saves ~$9/115GB).
# Usage: ./run_gta.sh --model <model> [--providers spec...] [--port PORT] [python args...]
#   --model <model>           required. o3, qwen, qwen 7b/8b, qwen 72b, qwen 32b, qwen35vl, qwen38 (Qwen3.8-27B-FP8;
#                             add "bf16" for Qwen/Qwen3.8-27B), gemma4, or opencua
#   --providers <spec>...     providers/hosts. Format: provider:count or host:count.
#                             Host names (local, vmhost1, gpu-node*) auto-map to singularity.
#                             E.g. --providers local:10 vmhost1:10 docker:10
#   --num_envs <N>            parallel environments (default: 4, overridden by --providers)
#   --port <PORT>             planner vLLM port (default: 8000 for qwen, 8002 for opencua)
#   --task_ids <path|ids...>  run only tasks from one or more .txt files and/or inline ids
#                             (bare task ids or domain/task_id); duplicate ids are deduplicated.
#                             With --resume, the shell adds --force_rerun_task so listed tasks rerun even if completed.
#                             Each (run, selection) force-reruns at most once: recorded in <run_dir>/force_rerun_done.json;
#                             delete that marker to force the same selection again.
#   --policy_only             planner-only mode (no judge/ranker)
#   --policy_judge            vanilla policy + judge (no tutorial by default)
#   --rag_policy              put task tutorial into policy (use with --policy_only or --policy_judge)
#   --rag_judge               put task tutorial into judge (implies --policy_judge, except --rwom)
#   --vanilla_policy_judge    with --gt_rollout or --rwom, disable tutorial/RAG prompts
#   --webdreamer              WebDreamer baseline (no tutorial); --rollout_horizon = planning horizon H, predicted states per simulation (default 1)
#   --ai_tutorials            use OSTutorial/gemini instead of the human tutorial root when RAG tutorials are enabled
#   --judge_port <PORT>       use separate vLLM for judge on this port (if omitted, judge shares policy vLLM)
#   --adaptive_settle_per_step BOOL   adaptive dhash settle after each action (main VM + GT-rollout candidates). Default: True.
#   --adaptive_settle_setup BOOL      adaptive dhash settle after initial task setup (3 screenshots @ 5s). Default: True.
#   --adaptive_settle_post_task BOOL  adaptive dhash settle after task ends, before evaluation (same 3@5s). Default: True.
#   --skip_proxy_tasks                skip tasks with "proxy": true in their example JSON (bot-protected sites via DataImpulse).
#   Combinations: --rag_policy --policy_only | --policy_judge | --rag_judge | --rag_policy --policy_judge | --rag_policy --rag_judge
#
# Examples:
#   ./run_gta.sh --model qwen
#   ./run_gta.sh --model qwen --num_envs 4 --port 8000
#   ./run_gta.sh --model qwen --num_envs 4 --port 8004 --max_steps 50
#   ./run_gta.sh --model "qwen 7b"
#   ./run_gta.sh --model "qwen 8b"
#   ./run_gta.sh --model "qwen 72b" --num_envs 8
#   ./run_gta.sh --model qwen --providers local:10 vmhost1:10 docker:10

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/gt_preflight_memory.sh"
PARENT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

# ===========================================================================
# Environment loading
# ===========================================================================

_GTA_CALLER_ENV_VARS=(
    SINGULARITY_LOCAL_OVERLAY_BASE
    RAM_SIZE
    CPU_CORES
    VM_LAUNCH_OVERCOMMIT_RATIO
    OSWORLD_QMP_SNAPSHOTS
    OSWORLD_QMP_VMSTATE_SHM
    OSWORLD_QMP_VMSTATE_ROOT
    OSWORLD_QMP_VMSTATE_SIZE
    OSWORLD_QMP_VMSTATE_PREFLIGHT_SIZE
    OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE
    GT_ROLLOUT_SERIAL_VMSTATE_LOAD
    GT_ROLLOUT_CONCURRENT_VMSTATE_LOAD
    GT_ROLLOUT_VMSTATE_COPIES
    GT_ROLLOUT_VMSTATE_COPY_BASE
    VLLM_PLANNER_BASE_URL
    VLLM_PLANNER_API_KEY
    PLANNER_MODEL
    GTA1_SERVICE_URL
    GTA1_API_KEY
    GTA1_MODEL_NAME
)

_gta_save_caller_env() {
    local _name
    for _name in "${_GTA_CALLER_ENV_VARS[@]}"; do
        if [ "${!_name+x}" = x ]; then
            printf -v "__GTA_CALLER_${_name}" '%s' "${!_name}"
            printf -v "__GTA_CALLER_${_name}_SET" '%s' "1"
        fi
    done
}

_gta_restore_caller_env() {
    local _name _set_name _value_name
    for _name in "${_GTA_CALLER_ENV_VARS[@]}"; do
        _set_name="__GTA_CALLER_${_name}_SET"
        _value_name="__GTA_CALLER_${_name}"
        if [ "${!_set_name:-0}" = "1" ]; then
            printf -v "$_name" '%s' "${!_value_name}"
            export "$_name"
        fi
    done
}

_gta_save_caller_env
GTA_LOADED_ENV_FILE=""
if [ -f "$PARENT_DIR/.env" ]; then
    set -a; source "$PARENT_DIR/.env"; set +a
    GTA_LOADED_ENV_FILE="$PARENT_DIR/.env"
elif [ -f "$SCRIPT_DIR/.env" ]; then
    set -a; source "$SCRIPT_DIR/.env"; set +a
    GTA_LOADED_ENV_FILE="$SCRIPT_DIR/.env"
fi
_gta_restore_caller_env

# Make this run's process tree (workers and the VMs they start) the preferred
# OOM victim over vLLM servers that share the job's memory cgroup. Otherwise a
# memcg OOM kills the largest process, the policy vLLM, and every later task
# fails with "vLLM backend unavailable" (q38-gt50h2/h3 on 2026-10-07). Raising
# one's own score needs no privilege; children inherit it.
if [ -n "${OSWORLD_RUN_OOM_SCORE_ADJ:-}" ]; then
    echo "$OSWORLD_RUN_OOM_SCORE_ADJ" > /proc/self/oom_score_adj 2>/dev/null || true
fi

# Reap VMs of this Slurm job whose worker has exited. GT warm-pool and
# candidate VMs are missing from the run's cleanup manifest, so a run that ends
# abnormally leaves them running inside the job's memory cgroup: on 2026-10-09
# q38-gt50h2 held 43 such VMs (~150 GB) and every new run failed its memory
# preflight for 15 h, and q38-gt50h3 took 48 OOM kills. A live VM always has
# its worker (the pid in its instance-<ts>-<pid> name) as an ancestor; after
# the worker exits the VM is reparented. OSWORLD_REAP_ORPHAN_VMS=1 kills such
# VMs and removes /dev/shm state whose worker is gone; "dry" only reports.
_reap_orphan_job_vms() {
    local _mode="${OSWORLD_REAP_ORPHAN_VMS:-0}" _user _qp _id _owner _anc _found _n=0 _d _e _now _ts
    case "$_mode" in 1|dry) ;; *) return 0 ;; esac
    [ -n "${SLURM_JOB_ID:-}" ] || return 0
    _user="$(id -un)"
    for _qp in $(pgrep -u "$_user" -x qemu 2>/dev/null; pgrep -u "$_user" -x qemu-system-x86 2>/dev/null); do
        grep -q "/job_${SLURM_JOB_ID}/" "/proc/$_qp/cgroup" 2>/dev/null || continue
        _id="$(tr '\0' '\n' < "/proc/$_qp/cmdline" 2>/dev/null | grep -o 'instance-[0-9]*-[0-9]*' | head -1)"
        [ -n "$_id" ] || continue
        _owner="${_id##*-}"
        _anc="$_qp"; _found=0
        for _ in 1 2 3 4 5 6 7 8; do
            _anc="$(ps -o ppid= -p "$_anc" 2>/dev/null | tr -d ' ')"
            { [ -n "$_anc" ] && [ "$_anc" != 0 ]; } || break
            if [ "$_anc" = "$_owner" ]; then _found=1; break; fi
        done
        [ "$_found" = 1 ] && continue
        if [ "$_mode" = dry ]; then
            echo "🧹 [dry] orphan VM pid=$_qp ($_id) of job ${SLURM_JOB_ID}"
        elif kill "$_qp" 2>/dev/null; then
            _n=$((_n + 1))
        fi
    done
    [ "$_n" -gt 0 ] && echo "🧹 Reaped ${_n} orphan VM(s) of job ${SLURM_JOB_ID} whose worker had exited."
    # /dev/shm state of instances whose worker is gone (and no VM still uses it).
    [ "$_mode" = 1 ] || return 0
    [ "$_n" -gt 0 ] && sleep 10
    _now="$(date +%s)"; _n=0
    for _d in "${OSWORLD_QMP_VMSTATE_ROOT:-/dev/shm/osworld-qmp-vmstate}"/instance-* \
              "${SINGULARITY_LOCAL_OVERLAY_BASE:-/dev/shm/osworld-singularity}"/overlays/instance-* \
              "${SINGULARITY_LOCAL_OVERLAY_BASE:-/dev/shm/osworld-singularity}"/storage/instance-*; do
        [ -e "$_d" ] || continue
        _id="${_d##*/instance-}"; _ts="${_id%%-*}"; _owner="${_id##*-}"
        [[ "$_ts" =~ ^[0-9]+$ && "$_owner" =~ ^[0-9]+$ ]] || continue
        [ $((_now - _ts)) -gt 600 ] || continue
        kill -0 "$_owner" 2>/dev/null && continue
        pgrep -u "$_user" -f "instance-${_id}/" >/dev/null 2>&1 && continue
        rm -rf "$_d" && _n=$((_n + 1))
    done
    [ "$_n" -gt 0 ] && echo "🧹 Removed ${_n} /dev/shm VM state dir(s) whose worker had exited."
    return 0
}
_reap_orphan_job_vms || true

# Backward compat: .env may use POLICY_* (renamed from PLANNER_*)
PLANNER_MODEL=${PLANNER_MODEL:-$POLICY_MODEL}
GTA1_PLANNER_JITTER_SECONDS=${GTA1_PLANNER_JITTER_SECONDS:-$GTA1_POLICY_JITTER_SECONDS}
VLLM_PLANNER_BASE_URL=${VLLM_PLANNER_BASE_URL:-$VLLM_POLICY_BASE_URL}
VLLM_PLANNER_API_KEY=${VLLM_PLANNER_API_KEY:-$VLLM_POLICY_API_KEY}

VM_OVERCOMMIT_RATIO=${VM_OVERCOMMIT_RATIO:-4.0}
# Host-pressure launch gate: skip launching a VM when 1-min load average per
# core exceeds this. Default 4.0; raised to allow denser packing when stacking
# runs on a node. Exported so the Python provider pool reads it.
export OSWORLD_PROVIDER_PRESSURE_MAX_LOAD_PER_CORE="${OSWORLD_PROVIDER_PRESSURE_MAX_LOAD_PER_CORE:-8}"
PYTHON_BIN=${PYTHON_BIN:-python3}

# Keep BLAS/OpenMP libraries from spawning one thread per core under tight
# process limits; callers can still override these before invoking the script.
export OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-1}"
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-1}"
export MKL_NUM_THREADS="${MKL_NUM_THREADS:-1}"
export NUMEXPR_NUM_THREADS="${NUMEXPR_NUM_THREADS:-1}"
export VECLIB_MAXIMUM_THREADS="${VECLIB_MAXIMUM_THREADS:-1}"
export BLIS_NUM_THREADS="${BLIS_NUM_THREADS:-1}"

# ===========================================================================
# Python version check
# ===========================================================================

_find_osworld_python() {
    local candidates=()
    [ -n "${CONDA_PREFIX:-}" ] && candidates+=("$CONDA_PREFIX/bin/python")
    [ -n "${CONDA_EXE:-}" ] && candidates+=("$(dirname "$(dirname "$CONDA_EXE")")/envs/osworld/bin/python")
    [ -n "${HOME:-}" ] && candidates+=("$HOME/anaconda3/envs/osworld/bin/python")

    local cand ver major minor
    for cand in "${candidates[@]}"; do
        [ -x "$cand" ] || continue
        ver="$("$cand" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
        [ -n "$ver" ] || continue
        major="${ver%%.*}"
        minor="${ver#*.}"
        if [ "$major" -gt 3 ] || { [ "$major" -eq 3 ] && [ "$minor" -ge 10 ]; }; then
            echo "$cand"
            return 0
        fi
    done
    return 1
}

_pyver="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo "")"
if { [ -z "$_pyver" ] || { [ "${_pyver%%.*}" -lt 3 ] || { [ "${_pyver%%.*}" -eq 3 ] && [ "${_pyver#*.}" -lt 10 ]; }; }; } \
   && { [ -z "${PYTHON_BIN:-}" ] || [ "$PYTHON_BIN" = "python3" ]; }; then
    _fallback_python="$(_find_osworld_python || true)"
    if [ -n "$_fallback_python" ] && [ "$_fallback_python" != "$PYTHON_BIN" ]; then
        echo "ℹ️  PYTHON_BIN=$PYTHON_BIN is unavailable or too old; using osworld Python at $_fallback_python"
        PYTHON_BIN="$_fallback_python"
        _pyver="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo "")"
    fi
fi

if [ -z "$_pyver" ]; then
    echo "❌ Error: could not run PYTHON_BIN=$PYTHON_BIN to determine Python version."
    echo "   Activate your conda env (e.g. \`conda activate osworld\`) or set PYTHON_BIN to the correct interpreter."
    exit 1
fi
_pymajor="${_pyver%%.*}"
_pyminor="${_pyver#*.}"
if [ "$_pymajor" -lt 3 ] || { [ "$_pymajor" -eq 3 ] && [ "$_pyminor" -lt 10 ]; }; then
    echo "❌ Error: Python >= 3.10 required, but PYTHON_BIN=$PYTHON_BIN is Python $_pyver."
    echo "   Fix: \`conda activate osworld\` (recommended) or export PYTHON_BIN=/path/to/python3.10+ before running."
    exit 1
fi

# ===========================================================================
# Helper functions
# ===========================================================================

_usage() {
    echo "Usage: $0 [--model <model>] [--providers spec...] [--port PORT] [python args...]"
    echo "  --model <model>           o3, qwen, qwen 7b/8b, qwen 72b, qwen 32b, qwen35vl, gemma4, or opencua"
    echo "                            If omitted, auto-detected from vLLM server on planner port."
    echo "  --providers <spec>...     providers/hosts. host:count auto-maps to singularity."
    echo "                            E.g. local:10, vmhost1:10, docker:10, aws:4"
    echo "  --num_envs <N>            parallel environments (default: 4, overridden by --providers)"
    echo "  --port <PORT>             planner vLLM port (e.g. 8000, 8004)"
    echo "  --policy_only             planner-only mode (no judge). Alias: --vannila, --vanilla"
    echo "  --policy_judge            vanilla policy + judge (no tutorial by default). Alias: --judge"
    echo "  --rag_policy              put task tutorial into policy (use with --policy_only or --policy_judge)"
    echo "  --rag_judge               put task tutorial into judge (implies --policy_judge, except --rwom)"
    echo "  --vanilla_policy_judge    with --gt_rollout or --rwom, keep policy-judge selection but disable tutorial/RAG prompts"
    echo "  --webdreamer              WebDreamer baseline (no tutorial); --rollout_horizon = planning horizon H, predicted states per simulation (default 1)"
    echo "  --ai_tutorials            use OSTutorial/gemini instead of the human tutorial root when RAG tutorials are enabled"
    echo "  --ai_tutorials_for_human_tutorial_tasks"
    echo "                            shortcut for --ai_tutorials --task_ids OSTutorial/task_lists/tasks_with_human_tutorials.txt"
    echo "  --judge_port <PORT>       use separate vLLM for judge on this port (e.g. 8003)"
    echo "                            If omitted, judge shares the same vLLM as policy."
    echo "  --judge_seperate_vllm     (legacy) same as --judge_port 8003"
    echo "  --zoom_in                 enable zoom-in (ReGround) for grounding: 2-pass for higher precision (2x grounding latency)"
    echo "  --task_ids <path|ids...>  run only tasks from one or more text files and/or inline ids; passed through to Python"
    echo "                              Duplicate ids across files/inline values are deduplicated."
    echo "                              With --resume, auto-adds --force_rerun_task (rerun even if completed)"
    echo "                              Marker <run_dir>/force_rerun_done.json makes each selection force-rerun at most once; delete it to redo"
    echo "  --reuse_actions_from <run_id>  strict action replay from a previous run (no live planner fallback by default)"
    echo "  --reuse_actions_allow_live_fallback  allow replay to fall back to live planner/grounding when cached steps run out"
    echo "  --skip_proxy_tasks        skip tasks whose example JSON has \"proxy\": true"
    echo "  Other args (--webp, --max_steps N, etc.) are passed to Python."
    echo ""
    echo "Examples:"
    echo "  $0 --model qwen --providers local:10"
    echo "  $0 --model qwen --providers vmhost1:10"
    echo "  $0 --model qwen --providers local:10 vmhost1:10"
    echo "  $0 --model qwen --providers local:10 vmhost1:10 docker:10"
    echo "  $0 --model qwen --providers docker:4"
    echo "  $0 --model qwen --providers aws:4"
    echo "  $0 --model \"qwen 72b\" --providers local:8 --max_steps 50"
    echo "  $0 --model qwen --resume 2026_03_22@232640_gpub-1 --task_ids rag_policy_error_task_ids.txt"
}

_KNOWN_PROVIDERS="aws virtualbox vmware docker azure singularity aliyun volcengine"
_is_known_provider() {
    local name="$1" p
    for p in $_KNOWN_PROVIDERS; do [ "$name" = "$p" ] && return 0; done
    return 1
}

_has_py_flag() {
    local needle="$1" arg
    for arg in "${PYTHON_EXTRA_ARGS[@]}"; do
        if [ "$arg" = "$needle" ] || [[ "$arg" == "$needle="* ]]; then
            return 0
        fi
    done
    return 1
}

_py_arg_value() {
    local needle="$1" default_value="${2:-}" idx arg next_idx
    idx=0
    while [ $idx -lt ${#PYTHON_EXTRA_ARGS[@]} ]; do
        arg="${PYTHON_EXTRA_ARGS[$idx]}"
        if [ "$arg" = "$needle" ]; then
            next_idx=$((idx + 1))
            if [ $next_idx -lt ${#PYTHON_EXTRA_ARGS[@]} ]; then
                echo "${PYTHON_EXTRA_ARGS[$next_idx]}"
                return 0
            fi
        elif [[ "$arg" == "$needle="* ]]; then
            echo "${arg#*=}"
            return 0
        fi
        idx=$((idx + 1))
    done
    echo "$default_value"
}

_parallel_rollout_num_actions() {
    local raw
    raw="$(_py_arg_value "--num_actions" "3")"
    "$PYTHON_BIN" - "$raw" <<'PY'
import sys

try:
    value = int(float(sys.argv[1]))
except (TypeError, ValueError):
    value = 3
print(max(1, value))
PY
}

_parallel_rollout_requested() {
    _has_py_flag "--parallel_rollout" || _has_py_flag "--parallel_rollout_max_ram"
}

_parallel_rollout_vm_multiplier() {
    if ! _has_py_flag "--gt_rollout" || ! _parallel_rollout_requested; then
        echo "1"
        return 0
    fi
    local num_actions
    num_actions="$(_parallel_rollout_num_actions)"
    "$PYTHON_BIN" - "$num_actions" <<'PY'
import sys

num_actions = max(1, int(float(sys.argv[1])))
print(num_actions + 1)
PY
}

_clear_stale_gt_rollout_mode_env() {
    if ! _has_py_flag "--gt_rollout"; then
        return 0
    fi

    unset GT_ROLLOUT_WARM_POOL
    unset GT_ROLLOUT_VMSTATE_LOAD_STAGGER_S
    unset GT_ROLLOUT_SERIAL_VMSTATE_LOAD
    unset GT_ROLLOUT_CONCURRENT_VMSTATE_LOAD
    unset GT_ROLLOUT_VMSTATE_COPIES
    unset GT_ROLLOUT_VMSTATE_COPY_BASE
    unset SINGULARITY_LOCAL_OVERLAY_BASE
    unset OSWORLD_QMP_VMSTATE_SHM
    unset OSWORLD_QMP_VMSTATE_SIZE
    unset OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE

    if ! _parallel_rollout_requested; then
        return 0
    fi

    # Mirrors configs/hyperparams_mode_defaults.yaml (the Python side clears
    # and re-derives these env vars from args); exported here so the memory
    # preflight below accounts for the /dev/shm vmstate + overlays.
    # Every rollout candidate gets an isolated external vmstate copy. The
    # preflight below charges the original plus all candidate copies.
    export GT_ROLLOUT_WARM_POOL=1
    export GT_ROLLOUT_VMSTATE_COPIES=per_candidate
    export SINGULARITY_LOCAL_OVERLAY_BASE=/dev/shm/osworld-singularity
    export OSWORLD_QMP_VMSTATE_SHM=1
    export OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE=osworld-vmstate
}

# --- vLLM wait/detect (shared by planner, grounding, judge) ---------------

# GTA1_VLLM_WAIT_IN_WORKERS=1: the servers
# may still be starting, so the waits and model detection below return at once.
# _detect_vllm_model reports the served names the caller exports instead
# (GTA1_MODEL_NAME for grounding, OSWORLD_BATCH_SERVED_MODEL for policy and
# judge), and each worker waits for the servers after booting its first VM
# (scripts/python/gta1/preflight.py wait_for_vllm_in_worker).
_vllm_waits_in_workers() { [ "${GTA1_VLLM_WAIT_IN_WORKERS:-0}" = 1 ]; }

# Hard ceiling for the vLLM waits below. An orphaned launcher (its slurm job was
# cancelled, so the vLLM died with it) otherwise waits forever while holding the
# GT-rollout host capacity reservation, blocking every later run on that host.
# VLLM_WAIT_ABORT_SEC=0 restores the old wait-forever behavior.
_vllm_wait_abort_sec() {
    local max_wait="$1" ceiling="${VLLM_WAIT_ABORT_SEC:-}"
    if [ -z "$ceiling" ]; then
        ceiling=$((max_wait * 6))
        if [ "$ceiling" -lt 3600 ]; then
            ceiling=3600
        fi
    fi
    printf '%s\n' "$ceiling"
}

_vllm_wait_abort_if_expired() {
    local label="$1" what="$2" port="$3" elapsed="$4" abort_at="$5"
    [ "$abort_at" -gt 0 ] || return 0
    [ "$elapsed" -ge "$abort_at" ] || return 0
    echo "❌ ${label} vLLM ${what} still unavailable at port ${port} after ${elapsed}s (ceiling ${abort_at}s); aborting run so the host capacity reservation is released."
    exit 1
}

_wait_for_vllm() {
    _vllm_waits_in_workers && return 0
    local label="$1" port="$2" max_wait="${3:-600}" interval="${4:-10}"
    local elapsed=0 notified=0 abort_at probe_max_time="${VLLM_PROBE_MAX_TIME_SEC:-10}"
    abort_at="$(_vllm_wait_abort_sec "$max_wait")"
    while ! curl -fsS --connect-timeout 5 --max-time "$probe_max_time" "http://127.0.0.1:${port}/v1/models" >/dev/null 2>&1; do
        if [ "$elapsed" -ge "$max_wait" ] && [ "$notified" -eq 0 ]; then
            echo "⚠️  ${label} vLLM not reachable at port ${port} after ${max_wait}s; continuing to wait."
            notified=1
        fi
        echo "⏳ Waiting for ${label} vLLM at port ${port}... (${elapsed}s / ${max_wait}s)"
        sleep "$interval"
        elapsed=$((elapsed + interval))
        _vllm_wait_abort_if_expired "$label" "reachability" "$port" "$elapsed" "$abort_at"
    done
    echo "✓ ${label} vLLM reachable at port ${port}"
}

_vllm_chat_probe() {
    local port="$1" model="$2" timeout="${3:-30}" api_key="${4:-}"
    local mode="${5:-text}"
    "$PYTHON_BIN" - "$port" "$model" "$timeout" "$api_key" "$mode" <<'PY' >/dev/null 2>&1
import base64
import json
import os
import struct
import sys
import urllib.request
import zlib

port, model, timeout, api_key, mode = (
    sys.argv[1],
    sys.argv[2],
    float(sys.argv[3]),
    sys.argv[4],
    sys.argv[5] if len(sys.argv) > 5 else "text",
)
base_url = f"http://127.0.0.1:{port}/v1"
headers = {"Content-Type": "application/json"}
if api_key:
    headers["Authorization"] = f"Bearer {api_key}"

if not model:
    req = urllib.request.Request(f"{base_url}/models", headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=min(timeout, 10.0)) as resp:
        data = json.loads(resp.read() or b"{}")
    models = data.get("data") or []
    if models:
        model = str(models[0].get("id") or "")

if not model:
    raise SystemExit(1)

def env_int(name, default, low=2, high=4096):
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def png_data_url(width, height):
    def chunk(kind, data):
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", crc)

    row = b"\x00" + (b"\x20\x40\x60" * width)
    raw = row * height
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, level=1))
        + chunk(b"IEND", b"")
    )
    encoded = base64.b64encode(png).decode("ascii")
    return f"data:image/png;base64,{encoded}"


content = "Reply with OK."
if mode.lower() in {"image", "multimodal", "mm"}:
    width = env_int("GTA1_VLLM_PREFLIGHT_IMAGE_WIDTH", 1920)
    height = env_int("GTA1_VLLM_PREFLIGHT_IMAGE_HEIGHT", 1080)
    content = [
        {
            "type": "text",
            "text": (
                "Reply with OK. This startup probe warms the multimodal "
                f"path for a {width}x{height} desktop screenshot."
            ),
        },
        {
            "type": "image_url",
            "image_url": {"url": png_data_url(width, height), "detail": "high"},
        },
    ]

payload = dict(
    model=model,
    messages=[dict(role="user", content=content)],
    max_tokens=4,
    temperature=0,
    n=1,
    # Qwen3.5+/3.8 think by default; with max_tokens=4 the whole budget goes
    # into <think> and `content` comes back None (reasoning parser) or as an
    # unfinished think block. Templates without a thinking switch ignore this.
    chat_template_kwargs={"enable_thinking": False},
)
req = urllib.request.Request(
    f"{base_url}/chat/completions",
    data=json.dumps(payload).encode("utf-8"),
    headers=headers,
    method="POST",
)
with urllib.request.urlopen(req, timeout=timeout) as resp:
    if resp.status != 200:
        raise SystemExit(1)
    data = json.loads(resp.read() or b"{}")
choices = data.get("choices") or []
if not choices:
    raise SystemExit(1)
message = choices[0].get("message") or {}
if message.get("content") is None:
    raise SystemExit(1)
PY
}

_wait_for_vllm_chat_completion() {
    _vllm_waits_in_workers && return 0
    local label="$1" port="$2" model="${3:-}" api_key="${4:-}"
    local max_wait="${5:-600}" interval="${6:-10}" probe_timeout="${7:-30}"
    local elapsed=0 notified=0 abort_at
    abort_at="$(_vllm_wait_abort_sec "$max_wait")"

    case "${GTA1_VLLM_PREFLIGHT_CHAT:-1}" in
        0|false|FALSE|False|no|NO|No|off|OFF|Off)
            echo "⏭️  GTA1_VLLM_PREFLIGHT_CHAT disabled; skipping ${label} chat-completion readiness probe."
            return 0
            ;;
    esac

    while ! _vllm_chat_probe "$port" "$model" "$probe_timeout" "$api_key"; do
        if [ "$elapsed" -ge "$max_wait" ] && [ "$notified" -eq 0 ]; then
            echo "⚠️  ${label} vLLM chat completion not ready at port ${port} after ${max_wait}s; continuing to wait."
            notified=1
        fi
        echo "⏳ Waiting for ${label} vLLM chat completion at port ${port}... (${elapsed}s / ${max_wait}s)"
        sleep "$interval"
        elapsed=$((elapsed + interval))
        _vllm_wait_abort_if_expired "$label" "chat completion" "$port" "$elapsed" "$abort_at"
    done
    echo "✓ ${label} vLLM chat completion ready at port ${port}"
}

_wait_for_vllm_multimodal_chat_completion() {
    _vllm_waits_in_workers && return 0
    local label="$1" port="$2" model="${3:-}" api_key="${4:-}"
    local max_wait="${5:-600}" interval="${6:-10}" probe_timeout="${7:-120}"
    local elapsed=0 notified=0 abort_at
    abort_at="$(_vllm_wait_abort_sec "$max_wait")"

    case "${GTA1_VLLM_PREFLIGHT_IMAGE:-1}" in
        0|false|FALSE|False|no|NO|No|off|OFF|Off)
            echo "⏭️  GTA1_VLLM_PREFLIGHT_IMAGE disabled; skipping ${label} multimodal warmup."
            return 0
            ;;
    esac

    while ! _vllm_chat_probe "$port" "$model" "$probe_timeout" "$api_key" image; do
        if [ "$elapsed" -ge "$max_wait" ] && [ "$notified" -eq 0 ]; then
            echo "⚠️  ${label} vLLM multimodal warmup not ready at port ${port} after ${max_wait}s; continuing to wait."
            notified=1
        fi
        echo "⏳ Waiting for ${label} vLLM multimodal warmup at port ${port}... (${elapsed}s / ${max_wait}s)"
        sleep "$interval"
        elapsed=$((elapsed + interval))
        _vllm_wait_abort_if_expired "$label" "multimodal warmup" "$port" "$elapsed" "$abort_at"
    done
    echo "✓ ${label} vLLM multimodal warmup complete at port ${port}"
}

_detect_vllm_model() {
    if _vllm_waits_in_workers; then
        # The servers may not answer yet: report the names the caller exported.
        case "$1" in
            Grounding) [ -z "${GTA1_MODEL_NAME:-}" ] || echo "$GTA1_MODEL_NAME" ;;
            *) [ -z "${OSWORLD_BATCH_SERVED_MODEL:-}" ] || echo "$OSWORLD_BATCH_SERVED_MODEL" ;;
        esac
        return 0
    fi
    local label="$1" port="$2"
    local detected probe_max_time="${VLLM_PROBE_MAX_TIME_SEC:-10}"
    detected=$(curl -fsS --connect-timeout 5 --max-time "$probe_max_time" "http://127.0.0.1:${port}/v1/models" 2>/dev/null \
        | "$PYTHON_BIN" -c "import sys,json; print(json.load(sys.stdin)['data'][0]['id'])" 2>/dev/null) || true
    if [ -n "$detected" ]; then
        echo "✓ ${label} model: ${detected}" >&2
        echo "$detected"
    else
        echo "⚠️  Could not auto-detect ${label} model name" >&2
    fi
}

# Infer --model family from a detected vLLM model name (e.g. "Qwen/Qwen3-VL-8B-Instruct" → "qwen 8b")
_infer_model_family() {
    local detected="$1"
    local lower
    lower=$(echo "$detected" | tr '[:upper:]' '[:lower:]')
    if [[ "$lower" == *"opencua"* ]]; then
        echo "opencua"
    elif [[ "$lower" == *"gemma"* ]]; then
        echo "gemma4"
    elif [[ "$lower" == *"qwen"* ]]; then
        if [[ "$lower" == *"3.8"* ]] || [[ "$lower" == *"qwen38"* ]]; then
            if [[ "$lower" == *"fp8"* ]]; then
                echo "qwen38-27b"
            else
                echo "qwen38-27b-bf16"
            fi
        elif [[ "$lower" == *"3.5"* ]] || [[ "$lower" == *"35-vl"* ]] || [[ "$lower" == *"35vl"* ]]; then
            if [[ "$lower" =~ 27[bB] ]]; then
                echo "qwen35vl-27b"
            else
                echo "qwen35vl"
            fi
        elif [[ "$lower" =~ (72|70)[bB] ]]; then echo "qwen 72b"
        elif [[ "$lower" =~ (32|30)[bB] ]]; then echo "qwen 32b"
        elif [[ "$lower" =~ (7|8)[bB] ]]; then echo "qwen 8b"
        else echo "qwen"
        fi
    else
        echo ""
    fi
}

# --- Judge vLLM setup (shared by qwen, opencua) ---------------------------

_setup_judge_vllm() {
    JUDGE_ARGS=()
    if [ -z "${JUDGE_PORT:-}" ]; then
        return 0
    fi

    VLLM_JUDGE_BASE_URL=${VLLM_JUDGE_BASE_URL:-"http://localhost:${JUDGE_PORT}/v1"}
    VLLM_JUDGE_API_KEY=${VLLM_JUDGE_API_KEY:-"EMPTY"}
    echo "🔌 Using judge vLLM at: $VLLM_JUDGE_BASE_URL (JUDGE_PORT=$JUDGE_PORT)"

    _wait_for_vllm "Judge" "$JUDGE_PORT" "${JUDGE_WAIT_MAX_SEC:-300}" "${JUDGE_WAIT_INTERVAL:-5}"

    local _judge_model
    _judge_model="$(_detect_vllm_model "Judge" "$JUDGE_PORT")"

    if [ -n "$_judge_model" ]; then
        JUDGE_ARGS=(--judge_seperate_vllm --vllm_judge_base_url "$VLLM_JUDGE_BASE_URL" --vllm_judge_api_key "$VLLM_JUDGE_API_KEY" --judge_model "$_judge_model")
    else
        JUDGE_ARGS=(--judge_seperate_vllm --vllm_judge_base_url "$VLLM_JUDGE_BASE_URL" --vllm_judge_api_key "$VLLM_JUDGE_API_KEY")
    fi
}

# --- Provider normalization ------------------------------------------------

_normalize_providers() {
    SINGULARITY_HOST_SPECS=()

    if [ ${#PROVIDERS_ARGS[@]} -gt 0 ]; then
        local _normalized_args=() _first_prov="" _total_envs=0
        for _pp in "${PROVIDERS_ARGS[@]}"; do
            local _name="${_pp%%:*}" _count="${_pp##*:}"
            local _name_lower
            _name_lower=$(echo "$_name" | tr '[:upper:]' '[:lower:]')

            if _is_known_provider "$_name_lower"; then
                _normalized_args+=("$_name_lower:$_count")
                [ -z "$_first_prov" ] && _first_prov="$_name_lower"
            else
                # Host shorthand: keep the requested count. Capacity is checked
                # later by GT rollout memory preflight and provider probes.
                _normalized_args+=("singularity:$_count")
                SINGULARITY_HOST_SPECS+=("$_name_lower:$_count")
                [ -z "$_first_prov" ] && _first_prov="singularity"
            fi
            _total_envs=$((_total_envs + _count))
        done
        PROVIDERS_ARGS=("${_normalized_args[@]}")
        PROVIDER_NAME="$_first_prov"
        NUM_ENVS=$_total_envs
        echo "📦 Mixed providers: ${PROVIDERS_ARGS[*]} (total $NUM_ENVS envs, primary provider: $PROVIDER_NAME)"
        if [ ${#SINGULARITY_HOST_SPECS[@]} -gt 0 ]; then
            echo "📦 Singularity host specs: ${SINGULARITY_HOST_SPECS[*]}"
        fi
    fi

    # Infer PROVIDER_NAME from --provider_name in PYTHON_EXTRA_ARGS if not already set
    if [ -z "${PROVIDER_NAME:-}" ] && [ "${#PYTHON_EXTRA_ARGS[@]}" -gt 0 ]; then
        local idx=0
        while [ $idx -lt ${#PYTHON_EXTRA_ARGS[@]} ]; do
            local arg="${PYTHON_EXTRA_ARGS[$idx]}"
            if [ "$arg" = "--provider_name" ]; then
                local next_idx=$((idx + 1))
                if [ $next_idx -lt ${#PYTHON_EXTRA_ARGS[@]} ]; then
                    PROVIDER_NAME="${PYTHON_EXTRA_ARGS[$next_idx]}"
                fi
                break
            elif [[ "$arg" == --provider_name=* ]]; then
                PROVIDER_NAME="${arg#--provider_name=}"
                break
            fi
            idx=$((idx + 1))
        done
    fi

    # Export singularity host env vars
    if [ ${#SINGULARITY_HOST_SPECS[@]} -eq 1 ]; then
        local _sing_host="${SINGULARITY_HOST_SPECS[0]%%:*}"
        if [ "$_sing_host" = "local" ]; then
            export SINGULARITY_SSH_VM_HOST="local"
            export SINGULARITY_SSH_HOST=""
            export SINGULARITY_REMOTE_HOST="localhost"
        else
            export SINGULARITY_SSH_VM_HOST="$_sing_host"
            export SINGULARITY_SSH_HOST="$_sing_host"
            export SINGULARITY_REMOTE_HOST="$_sing_host"
        fi
        echo "🖥️ Singularity host: $_sing_host"
    elif [ ${#SINGULARITY_HOST_SPECS[@]} -gt 1 ]; then
        echo "🖥️ Multi-host singularity: ${SINGULARITY_HOST_SPECS[*]} (per-worker env set by Python)"
    fi
}

# Serialize GT-rollout capacity admission per VM host. The lock lives on the
# shared project filesystem, so launchers from different worktrees/processes
# coordinate even when the VMs run on a remote host such as gpub-5. Holding the
# descriptor through cleanup prevents another run from spending headroom that
# this run already admitted. Kernel-owned flock state also disappears if the
# launcher and its inherited Python process tree die unexpectedly.
GT_HOST_CAPACITY_RESERVATION_FDS=()
GT_HOST_CAPACITY_RESERVATION_HOSTS=()

_gt_host_capacity_lock_path() {
    local _host="$1" _lock_host _lock_key _lock_dir
    _lock_host="$_host"
    if [ "$_lock_host" = "local" ]; then
        _lock_host="local-$(hostname -s 2>/dev/null || hostname 2>/dev/null || printf 'unknown-host')"
    fi
    _lock_key="$(printf '%s' "$_lock_host" | tr -c 'A-Za-z0-9_.-' '_')"
    _lock_dir="${OSWORLD_GT_HOST_CAPACITY_LOCK_DIR:-$PARENT_DIR/tmp/gta-host-capacity-locks}"
    mkdir -p "$_lock_dir" || return 1
    printf '%s/%s.lock\n' "$_lock_dir" "$_lock_key"
}

_gt_acquire_host_capacity_reservation() {
    local _host="$1" _lock_path _fd _wait_s _holder="" _launcher_host
    command -v flock >/dev/null 2>&1 || {
        echo "❌ Host capacity reservation: flock is unavailable; refusing unsynchronized GT-rollout launch."
        return 1
    }
    _lock_path="$(_gt_host_capacity_lock_path "$_host")" || {
        echo "❌ Host capacity reservation [${_host}]: could not create lock directory."
        return 1
    }
    exec {_fd}>>"$_lock_path" || {
        echo "❌ Host capacity reservation [${_host}]: could not open ${_lock_path}."
        return 1
    }

    _wait_s="${GT_ROLLOUT_HOST_CAPACITY_WAIT_SEC:-0}"
    if ! [[ "$_wait_s" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        echo "❌ GT_ROLLOUT_HOST_CAPACITY_WAIT_SEC must be a non-negative number, got '${_wait_s}'."
        exec {_fd}>&-
        return 1
    fi

    if ! flock -n "$_fd"; then
        _holder="$(head -n 1 "$_lock_path" 2>/dev/null || true)"
        echo "⏳ Host capacity reservation [${_host}] busy${_holder:+ (${_holder})}; waiting before memory preflight."
        if [ "$_wait_s" = "0" ]; then
            if ! flock "$_fd"; then
                echo "❌ Host capacity reservation [${_host}]: wait failed."
                exec {_fd}>&-
                return 1
            fi
        elif ! flock -w "$_wait_s" "$_fd"; then
            echo "❌ Host capacity reservation [${_host}]: timed out after ${_wait_s}s."
            exec {_fd}>&-
            return 1
        fi
    fi

    _launcher_host="$(hostname -s 2>/dev/null || hostname 2>/dev/null || printf 'unknown-host')"
    printf 'launcher=%s pid=%s target=%s acquired_utc=%s\n' \
        "$_launcher_host" "$$" "$_host" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        >"$_lock_path"
    GT_HOST_CAPACITY_RESERVATION_FDS+=("$_fd")
    GT_HOST_CAPACITY_RESERVATION_HOSTS+=("$_host")
    echo "🔒 Host capacity reservation [${_host}] acquired; held through VM cleanup."
}

_gt_acquire_host_capacity_reservations() {
    local -a _sorted_hosts=()
    local _host
    [ "$#" -gt 0 ] || return 0
    mapfile -t _sorted_hosts < <(printf '%s\n' "$@" | LC_ALL=C sort -u)
    for _host in "${_sorted_hosts[@]}"; do
        if ! _gt_acquire_host_capacity_reservation "$_host"; then
            _gt_release_host_capacity_reservations
            return 1
        fi
    done
}

_gt_release_host_capacity_reservations() {
    local _fd _host
    for _fd in "${GT_HOST_CAPACITY_RESERVATION_FDS[@]}"; do
        exec {_fd}>&- 2>/dev/null || true
    done
    for _host in "${GT_HOST_CAPACITY_RESERVATION_HOSTS[@]}"; do
        echo "🔓 Host capacity reservation [${_host}] released."
    done
    GT_HOST_CAPACITY_RESERVATION_FDS=()
    GT_HOST_CAPACITY_RESERVATION_HOSTS=()
}

_gt_validate_inherited_host_reservations() {
    local _expected="$1" _raw="${GT_ROLLOUT_INHERITED_RESERVATION_HOSTS:-}"
    local _raw_fds="${GT_ROLLOUT_INHERITED_RESERVATION_FDS:-}"
    local _raw_paths="${GT_ROLLOUT_INHERITED_RESERVATION_PATHS:-}"
    local _expected_path _expected_canonical _fd_target _path_canonical _fd _path
    local -a _hosts=() _fds=() _paths=()
    [ "${GT_ROLLOUT_INHERITED_RESERVATION:-0}" = "1" ] || return 0
    IFS=',' read -r -a _hosts <<< "$_raw"
    IFS=',' read -r -a _fds <<< "$_raw_fds"
    IFS=',' read -r -a _paths <<< "$_raw_paths"
    if [ "${#_hosts[@]}" -ne 1 ] || [ "${_hosts[0]:-}" != "$_expected" ]; then
        echo "❌ GT-rollout inherited reservation host metadata is missing or mismatched."
        return 1
    fi
    if [ "${#_fds[@]}" -ne 1 ] || [ "${#_paths[@]}" -ne 1 ] || \
            ! [[ "${_fds[0]:-}" =~ ^[0-9]+$ ]] || [ -z "${_paths[0]:-}" ]; then
        echo "❌ GT-rollout inherited reservation is missing valid FD/path metadata."
        return 1
    fi
    _fd="${_fds[0]}"
    _path="${_paths[0]}"
    [ -e "/proc/$$/fd/$_fd" ] || {
        echo "❌ GT-rollout inherited reservation FD ${_fd} is not open."
        return 1
    }
    _expected_path="$(_gt_host_capacity_lock_path "$_expected")" || return 1
    _expected_canonical="$(readlink -f -- "$_expected_path" 2>/dev/null)" || return 1
    _path_canonical="$(readlink -f -- "$_path" 2>/dev/null)" || return 1
    _fd_target="$(readlink -f -- "/proc/$$/fd/$_fd" 2>/dev/null)" || return 1
    if [ "$_path_canonical" != "$_expected_canonical" ] || \
            [ "$_fd_target" != "$_expected_canonical" ]; then
        echo "❌ GT-rollout inherited reservation FD/path does not match ${_expected_canonical}."
        return 1
    fi
    # A forged environment could point at the right file with an ordinary
    # open descriptor. Verify that a second opener is blocked before touching
    # the inherited descriptor itself; otherwise an unlocked descriptor could
    # self-acquire and appear valid.
    if flock -n -- "$_expected_canonical" -c ':' 2>/dev/null; then
        echo "❌ GT-rollout inherited reservation lock is not held by a parent."
        return 1
    fi
    if ! flock -n "$_fd"; then
        echo "❌ GT-rollout inherited reservation FD ${_fd} is not lock-held."
        return 1
    fi
}

_gt_early_exit_cleanup() {
    if [ "${_RUN_DIR_FILE_OWNED:-0}" -eq 1 ]; then
        rm -f "${_RUN_DIR_FILE:-}" 2>/dev/null || true
    fi
    _gt_release_host_capacity_reservations
}

_gt_host_capacity_signal_exit() {
    local _status="${1:-130}"
    trap - EXIT INT TERM HUP TSTP
    _gt_early_exit_cleanup
    exit "$_status"
}

# _resolve_mode performs preflight before the main cleanup handler is defined.
# These early traps cover admission failures and signals during lock waits.
trap _gt_early_exit_cleanup EXIT
trap '_gt_host_capacity_signal_exit 130' INT
trap '_gt_host_capacity_signal_exit 143' TERM HUP
trap '_gt_host_capacity_signal_exit 148' TSTP

# Apply a preflight-derived aggregate worker limit to one Singularity host.
# Duplicate aliases for the same host retain their original order and share
# the reduced budget. NUM_ENVS follows the effective provider total.
_gt_preflight_apply_host_worker_limit() {
    local _target_host="$1" _requested="$2" _safe="$3"
    local _remaining="$_safe" _matched=0 _host_spec _spec_host _spec_count
    local _canonical_host _keep _removed=0
    local -a _updated_host_specs=()

    for _host_spec in "${SINGULARITY_HOST_SPECS[@]}"; do
        _spec_host="${_host_spec%%:*}"
        _spec_count="${_host_spec##*:}"
        _canonical_host="$(printf '%s' "$_spec_host" | tr '[:upper:]' '[:lower:]')"
        if _gt_preflight_is_local_host "$_canonical_host"; then
            _canonical_host="local"
        fi
        if [ "$_canonical_host" != "$_target_host" ]; then
            _updated_host_specs+=("$_host_spec")
            continue
        fi

        _matched=1
        _keep="$_spec_count"
        if [ "$_keep" -gt "$_remaining" ]; then
            _keep="$_remaining"
        fi
        if [ "$_keep" -gt 0 ]; then
            _updated_host_specs+=("${_spec_host}:${_keep}")
        fi
        _remaining=$((_remaining - _keep))
        _removed=$((_removed + _spec_count - _keep))
    done

    if [ "$_matched" -eq 0 ]; then
        # Legacy --provider_name singularity --num_envs has no host specs.
        if [ ${#SINGULARITY_HOST_SPECS[@]} -eq 0 ] && \
                [ ${#PROVIDERS_ARGS[@]} -eq 0 ] && \
                [ "${PROVIDER_NAME:-}" = "singularity" ]; then
            _removed=$((_requested - _safe))
            NUM_ENVS="$_safe"
            return 0
        fi
        return 1
    fi

    SINGULARITY_HOST_SPECS=("${_updated_host_specs[@]}")
    NUM_ENVS=$((NUM_ENVS - _removed))
}

# Check one Singularity VM host using that host's worker count and memory
# state. Arithmetic stays on the launcher; cgroup, /dev/shm, and orphan probes
# run on the VM host itself.
_gt_preflight_check_singularity_host() {
    local _preflight_host="$1" _host_n="$2"
    local _num_actions _parallel_multiplier _effective_host_n _parallel_detail
    local _ram_gb _default_overhead_mb _overhead_mb _overhead_gb
    local _vmstate_capacity_gb _vmstate_preflight_gb _vmstate_sizes
    local _vmstate_reservation_source _vmstate_reservation_label
    local _per_vm_gb _vmstate_units _vmstate_units_per_worker _need_gb
    local _shm_overlay_vm_count _shm_overlay_vms_per_worker
    local _shm_vmstate_units _shm_vmstate_units_per_worker _vmstate_path _shm_need_gb
    local _cleanup_needed _snapshot _snapshot_rc
    local _cleanup_status _cleanup_removed _cleanup_max_before _cleanup_cur_before
    local _shm_avail_before _max _cur _max_src _shm_avail _shm_src
    local _root_avail _root_avail_gb="" _root_need_gb=0 _v
    local _cg_free_before_gb _cg_free_after_gb _shm_free_before_gb _shm_free_after_gb
    local _cgroup_failed=0 _shm_failed=0 _avail_gb="" _shm_avail_gb=""
    local _per_worker_gb _rollout_memory_label _failure_detail _shm_detail

    # Caller reads this after a failed check when auto-fit is enabled.
    GT_PREFLIGHT_MAX_SAFE_WORKERS=0
    GT_PREFLIGHT_SAFE_WORKERS_KNOWN=0

    _num_actions="$(_parallel_rollout_num_actions)"
    _parallel_multiplier="$(_parallel_rollout_vm_multiplier)"
    # Both inputs are normalized positive integers.
    _effective_host_n=$((_host_n * _parallel_multiplier))
    _parallel_detail=""
    if [ "$_parallel_multiplier" -gt 1 ]; then
        _parallel_detail="; parallel_rollout=${_host_n} workers x (${_num_actions}+1)=${_effective_host_n} VMs"
    fi

    _ram_gb=$("$PYTHON_BIN" - "$RAM_SIZE" <<'PY'
import re
import sys

raw = sys.argv[1].strip()
m = re.fullmatch(r"([0-9.]+)\s*([KkMmGgTt]?)(?:[Ii]?[Bb])?", raw)
if not m:
    raise SystemExit(f"bad RAM_SIZE={raw!r}")
value = float(m.group(1))
unit = m.group(2).lower() or "g"
scale = {"k": 1 / (1024.0 * 1024.0), "m": 1 / 1024.0, "g": 1.0, "t": 1024.0}
print(value * scale[unit])
PY
)
    _default_overhead_mb=1536
    if _parallel_rollout_requested && ! _has_py_flag "--parallel_rollout_max_ram"; then
        _default_overhead_mb="${OSWORLD_PARALLEL_ROLLOUT_PROVIDER_VM_OVERHEAD_MB:-512}"
    fi
    _overhead_mb="${OSWORLD_PROVIDER_VM_OVERHEAD_MB:-$_default_overhead_mb}"
    _overhead_gb=$("$PYTHON_BIN" - "$_overhead_mb" <<'PY'
import re
import sys

raw = (sys.argv[1] if len(sys.argv) > 1 else "1536").strip()
m = re.fullmatch(r"([0-9.]+)\s*([KkMmGgTt]?)(?:[Ii]?[Bb])?", raw)
if not m:
    raw = "1536"
    m = re.fullmatch(r"([0-9.]+)\s*([KkMmGgTt]?)(?:[Ii]?[Bb])?", raw)
value = float(m.group(1))
unit = m.group(2).lower() or "m"
scale = {"k": 1 / (1024.0 * 1024.0), "m": 1 / 1024.0, "g": 1.0, "t": 1024.0}
print(max(0.0, value * scale[unit]))
PY
)
    _vmstate_sizes=$("$PYTHON_BIN" - "$_ram_gb" \
        "${OSWORLD_QMP_VMSTATE_SHM:-0}" \
        "${OSWORLD_QMP_VMSTATE_SIZE:-}" \
        "${OSWORLD_QMP_VMSTATE_PREFLIGHT_SIZE:-}" \
        "${GT_ROLLOUT_WARM_POOL:-0}" \
        "${GT_ROLLOUT_VMSTATE_COPIES:-}" \
        "${OSWORLD_QMP_VMSTATE_ROOT:-}" <<'PY'
import re
import sys

ram_gb = float(sys.argv[1])
flag = (sys.argv[2] if len(sys.argv) > 2 else "0").strip().lower()
raw_size = (sys.argv[3] if len(sys.argv) > 3 else "").strip()
raw_preflight_size = (sys.argv[4] if len(sys.argv) > 4 else "").strip()
warm_pool_flag = (sys.argv[5] if len(sys.argv) > 5 else "0").strip().lower()
copy_mode = (sys.argv[6] if len(sys.argv) > 6 else "").strip().lower()
reflink_root = (sys.argv[7] if len(sys.argv) > 7 else "").strip()


def parse_size_gb(raw: str):
    if not raw:
        return None
    match = re.fullmatch(r"([0-9.]+)\s*([KkMmGgTt]?)(?:[Ii]?[Bb])?", raw)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).lower()
    scale = {
        "": 1 / (1024.0 * 1024.0 * 1024.0),
        "k": 1 / (1024.0 * 1024.0),
        "m": 1 / 1024.0,
        "g": 1.0,
        "t": 1024.0,
    }
    return max(0.0, value * scale[unit])


if flag not in {"1", "y", "yes", "true", "on"}:
    print("0.0|0.0|disabled")
    raise SystemExit
capacity_gb = parse_size_gb(raw_size)
# desktop_env/providers/singularity/config.sh defaults vmstate to RAM_SIZE + 1024MiB.
if capacity_gb is None:
    capacity_gb = ram_gb + 1.0

# Warm pools keep the main vmstate resident while per-candidate copies are
# short-lived sparse copies. Vmhost1's 56-QEMU production sample measured
# about 1.9 GiB per effective VM beyond the RAM + overhead budget; reserve
# 2.0 GiB. Lifetime host reservation prevents concurrent runs from each
# spending the same measured headroom. Non-warm paths retain full capacity.
preflight_gb = parse_size_gb(raw_preflight_size)
warm_pool = warm_pool_flag in {"1", "y", "yes", "true", "on"}
per_candidate = copy_mode in {
    "1",
    "true",
    "yes",
    "on",
    "per_candidate",
    "candidates",
}
if preflight_gb is not None:
    preflight_gb = min(capacity_gb, preflight_gb)
    source = "override"
elif reflink_root:
    # One master per worker (counted by the caller); its copies are reflinks.
    preflight_gb = capacity_gb
    source = "reflink-master"
elif warm_pool and per_candidate:
    preflight_gb = min(capacity_gb, 2.0)
    source = "calibrated-warm"
else:
    preflight_gb = capacity_gb
    source = "capacity"
print(f"{capacity_gb}|{preflight_gb}|{source}")
PY
)
    IFS='|' read -r _vmstate_capacity_gb _vmstate_preflight_gb _vmstate_reservation_source <<<"$_vmstate_sizes"
    _vmstate_reservation_label="physical reservation"
    if [ "$_vmstate_reservation_source" = "calibrated-warm" ]; then
        _vmstate_reservation_label="calibrated warm reservation"
    fi
    if [ -n "${OSWORLD_QMP_VMSTATE_PREFLIGHT_SIZE:-}" ] && \
            "$PYTHON_BIN" -c "raise SystemExit(0 if ${_vmstate_preflight_gb} < ${_vmstate_capacity_gb} else 1)"; then
        echo "⚠️  Preflight [${_preflight_host}]: vmstate physical reservation override (${_vmstate_preflight_gb} GB) is below device capacity (${_vmstate_capacity_gb} GB); launch may exceed the estimated budget."
    fi
    _per_vm_gb=$("$PYTHON_BIN" - "$_ram_gb" "$_overhead_gb" <<'PY'
import sys

print(float(sys.argv[1]) + float(sys.argv[2]))
PY
)

    if [ -n "${OSWORLD_QMP_VMSTATE_ROOT:-}" ]; then
        # The reflink accounting assumes master and copies live on the root.
        for _v in OSWORLD_QMP_VMSTATE_DIR GT_ROLLOUT_VMSTATE_COPY_BASE; do
            case "${!_v:-}" in
                ""|"${OSWORLD_QMP_VMSTATE_ROOT%/}"|"${OSWORLD_QMP_VMSTATE_ROOT%/}"/*) ;;
                *) echo "❌ Preflight: ${_v}=${!_v} is outside OSWORLD_QMP_VMSTATE_ROOT=${OSWORLD_QMP_VMSTATE_ROOT}; unset one of them." >&2; return 1 ;;
            esac
        done
    fi
    _vmstate_units="$_host_n"
    _vmstate_units_per_worker=1
    # On a reflink root the per-candidate copies share the master's blocks,
    # so only the masters (one per worker) take space.
    if [ -z "${OSWORLD_QMP_VMSTATE_ROOT:-}" ]; then
        case "$(printf '%s' "${GT_ROLLOUT_VMSTATE_COPIES:-}" | tr '[:upper:]' '[:lower:]')" in
            1|true|yes|on|per_candidate|candidates)
                _vmstate_units="$_effective_host_n"
                _vmstate_units_per_worker="$_parallel_multiplier"
                ;;
        esac
    fi
    _need_gb=$("$PYTHON_BIN" - "$_per_vm_gb" "$_effective_host_n" "$_vmstate_preflight_gb" "$_vmstate_units" <<'PY'
import math
import sys

per_vm_gb = float(sys.argv[1])
host_n = int(sys.argv[2])
vmstate_preflight_gb = float(sys.argv[3])
vmstate_units = int(sys.argv[4])
print(int(math.ceil(host_n * per_vm_gb + vmstate_units * vmstate_preflight_gb)))
PY
)

    _shm_overlay_vm_count=0
    _shm_overlay_vms_per_worker=0
    case "${SINGULARITY_LOCAL_OVERLAY_BASE:-}" in
        /dev/shm|/dev/shm/*)
            _shm_overlay_vm_count="$_effective_host_n"
            _shm_overlay_vms_per_worker="$_parallel_multiplier"
            ;;
    esac
    _shm_vmstate_units=0
    _shm_vmstate_units_per_worker=0
    _vmstate_path="${OSWORLD_QMP_VMSTATE_DIR:-${OSWORLD_QMP_VMSTATE_ROOT:-/dev/shm/osworld-qmp-vmstate}}"
    case "$(printf '%s' "${OSWORLD_QMP_VMSTATE_SHM:-0}" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on)
            case "$_vmstate_path" in
                /dev/shm|/dev/shm/*)
                    _shm_vmstate_units="$_vmstate_units"
                    _shm_vmstate_units_per_worker="$_vmstate_units_per_worker"
                    ;;
            esac
            ;;
    esac
    _shm_need_gb=$("$PYTHON_BIN" - "$_overhead_gb" "$_shm_overlay_vm_count" "$_vmstate_preflight_gb" "$_shm_vmstate_units" <<'PY'
import math
import sys

overhead_gb = float(sys.argv[1])
overlay_vm_count = int(sys.argv[2])
vmstate_preflight_gb = float(sys.argv[3])
vmstate_units = int(sys.argv[4])
print(int(math.ceil(overlay_vm_count * overhead_gb + vmstate_units * vmstate_preflight_gb)))
PY
)

    _cleanup_needed=0
    [ "$_shm_need_gb" -gt 0 ] && _cleanup_needed=1
    _snapshot_rc=0
    _snapshot="$(_gt_preflight_capture_host_snapshot \
        "$_preflight_host" "$PARENT_DIR" "$PYTHON_BIN" "$_cleanup_needed")" || _snapshot_rc=$?
    # Ignore harmless remote-shell banners; accept only the final complete
    # snapshot record emitted by the shared helper.
    _snapshot=$(printf '%s\n' "$_snapshot" | awk -F'|' 'NF == 11 {record=$0} END {print record}')
    if [ "$_snapshot_rc" -ne 0 ] || [ -z "$_snapshot" ]; then
        echo "❌ Preflight [${_preflight_host}]: memory probe failed; refusing unchecked GT-rollout launch."
        return 1
    fi
    IFS='|' read -r _cleanup_status _cleanup_removed _cleanup_max_before \
        _cleanup_cur_before _shm_avail_before _max _cur _max_src _shm_avail \
        _shm_src _root_avail <<<"$_snapshot"

    case "$_cleanup_status" in
        ok)
            if [ "${_cleanup_removed:-0}" -gt 0 ]; then
                echo "🧹 Preflight [${_preflight_host}] orphan cleanup: removed ${_cleanup_removed} verified stale instance dir(s)."
                if [[ "$_cleanup_max_before" =~ ^[0-9]+$ && "$_cleanup_cur_before" =~ ^[0-9]+$ && "$_max" =~ ^[0-9]+$ && "$_cur" =~ ^[0-9]+$ ]]; then
                    _cg_free_before_gb=$(((_cleanup_max_before - _cleanup_cur_before) / 1073741824))
                    _cg_free_after_gb=$(((_max - _cur) / 1073741824))
                    echo "   Cgroup free: ${_cg_free_before_gb} -> ${_cg_free_after_gb} GB."
                fi
                if [[ "$_shm_avail_before" =~ ^[0-9]+$ && "$_shm_avail" =~ ^[0-9]+$ ]]; then
                    _shm_free_before_gb=$((_shm_avail_before / 1073741824))
                    _shm_free_after_gb=$((_shm_avail / 1073741824))
                    echo "   /dev/shm free: ${_shm_free_before_gb} -> ${_shm_free_after_gb} GB."
                fi
            else
                echo "🧹 Preflight [${_preflight_host}] orphan cleanup: no verified stale instance dirs."
            fi
            ;;
        invalid)
            echo "⚠️  Preflight [${_preflight_host}] orphan cleanup returned an invalid count; using strict post-cleanup checks."
            ;;
        failed)
            echo "⚠️  Preflight [${_preflight_host}] orphan cleanup failed; using strict post-cleanup checks."
            ;;
    esac

    if [[ "$_max" =~ ^[0-9]+$ && "$_cur" =~ ^[0-9]+$ ]]; then
        _avail_gb=$("$PYTHON_BIN" -c "print(int((${_max} - ${_cur}) / (1024**3)))")
        echo "📊 Preflight [${_preflight_host}]: memory has ${_avail_gb} GB free, need ~${_need_gb} GB (${_effective_host_n} effective VMs${_parallel_detail} × ${_per_vm_gb} GB/VM (${_ram_gb} GB RAM_SIZE + ${_overhead_gb} GB overhead) + ${_vmstate_units} vmstate files × ${_vmstate_preflight_gb} GB ${_vmstate_reservation_label} (${_vmstate_capacity_gb} GB device capacity); limit source=${_max_src})"
        if [ "$_avail_gb" -lt "$_need_gb" ]; then
            _cgroup_failed=1
            echo "❌ Preflight [${_preflight_host}]: not enough memory headroom (${_avail_gb} GB free < ${_need_gb} GB needed)."
        fi
    else
        echo "⚠️  Preflight [${_preflight_host}]: could not read memory headroom; refusing unchecked GT-rollout launch."
        _cgroup_failed=1
    fi

    if [ "$_shm_need_gb" -gt 0 ]; then
        if [[ "$_shm_avail" =~ ^[0-9]+$ ]]; then
            _shm_avail_gb=$((_shm_avail / 1073741824))
            echo "📊 Preflight [${_preflight_host}]: /dev/shm has ${_shm_avail_gb} GB free, need ~${_shm_need_gb} GB (${_shm_overlay_vm_count} tmpfs-backed VMs × ${_overhead_gb} GB overhead budget + ${_shm_vmstate_units} vmstate files × ${_vmstate_preflight_gb} GB ${_vmstate_reservation_label}; limit source=${_shm_src})"
            if [ "$_shm_avail_gb" -lt "$_shm_need_gb" ]; then
                _shm_failed=1
                echo "❌ Preflight [${_preflight_host}]: not enough /dev/shm headroom (${_shm_avail_gb} GB free < ${_shm_need_gb} GB needed)."
            fi
        else
            echo "⚠️  Preflight [${_preflight_host}]: could not read /dev/shm headroom; refusing unchecked GT-rollout launch."
            _shm_failed=1
        fi
    fi

    # The reflink image has its own (smaller) capacity: the masters must fit it.
    if [ -n "${OSWORLD_QMP_VMSTATE_ROOT:-}" ]; then
        _root_need_gb=$("$PYTHON_BIN" -c "import math; print(math.ceil(${_vmstate_units} * ${_vmstate_preflight_gb}))")
        if [[ "$_root_avail" =~ ^[0-9]+$ ]]; then
            _root_avail_gb=$((_root_avail / 1073741824))
            echo "📊 Preflight [${_preflight_host}]: ${OSWORLD_QMP_VMSTATE_ROOT} has ${_root_avail_gb} GB free, need ~${_root_need_gb} GB (${_vmstate_units} vmstate masters × ${_vmstate_preflight_gb} GB)"
            if [ "$_root_avail_gb" -lt "$_root_need_gb" ]; then
                _shm_failed=1
                echo "❌ Preflight [${_preflight_host}]: not enough room on ${OSWORLD_QMP_VMSTATE_ROOT} (${_root_avail_gb} GB free < ${_root_need_gb} GB needed); mount a larger one with scripts/bash/mount_vmstate_xfs.sh."
            fi
        else
            echo "⚠️  Preflight [${_preflight_host}]: could not read ${OSWORLD_QMP_VMSTATE_ROOT} headroom (not mounted?); refusing unchecked GT-rollout launch."
            _shm_failed=1
        fi
    fi

    # Compute largest worker count that satisfies both current cgroup-memory
    # and /dev/shm budgets. Use same floored available-GB and ceiled-need model
    # as pass/fail checks above, so auto-fit cannot choose a count they reject.
    if [ -n "$_avail_gb" ] && \
            { [ "$_shm_need_gb" -eq 0 ] || [ -n "$_shm_avail_gb" ]; } && \
            { [ -z "${OSWORLD_QMP_VMSTATE_ROOT:-}" ] || [ -n "$_root_avail_gb" ]; }; then
        GT_PREFLIGHT_MAX_SAFE_WORKERS=$(
            "$PYTHON_BIN" - "$_avail_gb" "$_parallel_multiplier" \
                "$_per_vm_gb" "$_vmstate_units_per_worker" \
                "$_vmstate_preflight_gb" "${_shm_avail_gb:-0}" \
                "$_shm_overlay_vms_per_worker" \
                "$_shm_vmstate_units_per_worker" "$_overhead_gb" \
                "${_root_avail_gb:-}" <<'PY'
import math
import sys

available_gb = float(sys.argv[1])
parallel_multiplier = int(sys.argv[2])
per_vm_gb = float(sys.argv[3])
vmstate_units_per_worker = int(sys.argv[4])
vmstate_preflight_gb = float(sys.argv[5])
shm_available_gb = float(sys.argv[6])
shm_overlay_vms_per_worker = int(sys.argv[7])
shm_vmstate_units_per_worker = int(sys.argv[8])
overhead_gb = float(sys.argv[9])
root_available_gb = sys.argv[10] if len(sys.argv) > 10 else ""

memory_per_worker = (
    parallel_multiplier * per_vm_gb
    + vmstate_units_per_worker * vmstate_preflight_gb
)
limits = [math.floor(available_gb / memory_per_worker)]
shm_per_worker = (
    shm_overlay_vms_per_worker * overhead_gb
    + shm_vmstate_units_per_worker * vmstate_preflight_gb
)
if shm_per_worker > 0:
    limits.append(math.floor(shm_available_gb / shm_per_worker))
if root_available_gb and vmstate_units_per_worker * vmstate_preflight_gb > 0:
    limits.append(
        math.floor(float(root_available_gb) / (vmstate_units_per_worker * vmstate_preflight_gb))
    )
print(max(0, min(limits)))
PY
        )
        GT_PREFLIGHT_SAFE_WORKERS_KNOWN=1
    fi

    if [ "$_cgroup_failed" -eq 0 ] && [ "$_shm_failed" -eq 0 ]; then
        return 0
    fi

    _per_worker_gb=$("$PYTHON_BIN" -c "import math; print(math.ceil(${_parallel_multiplier} * ${_per_vm_gb} + ${_vmstate_units_per_worker} * ${_vmstate_preflight_gb}))")
    _rollout_memory_label="GT-rollout"
    _parallel_rollout_requested && _rollout_memory_label="--parallel_rollout"
    echo "   ${_rollout_memory_label} requires ~${_per_worker_gb} GB total memory budget per worker on ${_preflight_host}."
    echo "   Reduce --providers ${_preflight_host}:N / --num_envs, stop overlapping runs, or request more memory."

    if [ "${GT_ROLLOUT_PREFLIGHT_AUTO_FIT:-0}" = "1" ] && \
            [ "$GT_PREFLIGHT_SAFE_WORKERS_KNOWN" = "1" ] && \
            [[ "$GT_PREFLIGHT_MAX_SAFE_WORKERS" =~ ^[0-9]+$ ]] && \
            [ "$GT_PREFLIGHT_MAX_SAFE_WORKERS" -lt "$_host_n" ]; then
        echo "   Auto-fit can reduce ${_preflight_host} from ${_host_n} to ${GT_PREFLIGHT_MAX_SAFE_WORKERS} workers."
        return 1
    fi

    if [ "$_cgroup_failed" -eq 1 ] && [ -n "$_avail_gb" ]; then
        _failure_detail="${_effective_host_n} effective VMs from ${_host_n} workers x ${_parallel_multiplier}; ${_effective_host_n} VMs x ${_per_vm_gb} GB/VM + ${_vmstate_units} vmstate files x ${_vmstate_preflight_gb} GB ${_vmstate_reservation_label} (${_vmstate_capacity_gb} GB capacity)"
        if [ "$_shm_failed" -eq 1 ] && [ -n "$_shm_avail_gb" ]; then
            _failure_detail="${_failure_detail}; /dev/shm also has ${_shm_avail_gb} GB free < ${_shm_need_gb} GB needed"
        fi
    elif [ "$_shm_failed" -eq 1 ] && [ -n "$_shm_avail_gb" ]; then
        _shm_detail="${_shm_overlay_vm_count} tmpfs-backed VMs x ${_overhead_gb} GB overhead budget + ${_shm_vmstate_units} vmstate files x ${_vmstate_preflight_gb} GB ${_vmstate_reservation_label}"
    fi
    return 1
}

# --- Mode resolution -------------------------------------------------------

_resolve_mode() {
    # Resume + explicit task list: inject --force_rerun_task if missing
    local _has_resume=0 _has_task_ids=0 _idx=0 _pa _next
    while [ $_idx -lt ${#PYTHON_EXTRA_ARGS[@]} ]; do
        _pa="${PYTHON_EXTRA_ARGS[$_idx]}"
        if [ "$_pa" = "--resume" ]; then
            _next=$((_idx + 1))
            if [ $_next -lt ${#PYTHON_EXTRA_ARGS[@]} ] && [[ "${PYTHON_EXTRA_ARGS[$_next]}" != --* ]]; then
                _has_resume=1
            fi
        elif [[ "$_pa" == --resume=* ]] && [ -n "${_pa#--resume=}" ]; then
            _has_resume=1
        elif [ "$_pa" = "--task_ids" ] || [ "$_pa" = "--task_id" ]; then
            _has_task_ids=1
        fi
        _idx=$((_idx + 1))
    done
    HAS_RESUME=$_has_resume
    if [ "$_has_resume" -eq 1 ] && [ "$_has_task_ids" -eq 1 ]; then
        if ! _has_py_flag "--force_rerun_task"; then
            echo "🔁 --resume + --task_ids/--task_id: adding --force_rerun_task so selected tasks rerun even if already completed."
            PYTHON_EXTRA_ARGS+=(--force_rerun_task)
        fi
    fi

    # Detect --rwom and --gt_rollout
    HAS_RWOM=0
    _has_py_flag "--rwom" && HAS_RWOM=1

    HAS_GT_ROLLOUT=0
    _has_py_flag "--gt_rollout" && HAS_GT_ROLLOUT=1
    HAS_VANILLA_POLICY_JUDGE=0
    if [ "${RUN_VANILLA_POLICY_JUDGE:-0}" -eq 1 ] || _has_py_flag "--vanilla_policy_judge"; then
        HAS_VANILLA_POLICY_JUDGE=1
    fi
    if [ "${HAS_VANILLA_POLICY_JUDGE}" -eq 1 ]; then
        if [ "${HAS_GT_ROLLOUT}" -eq 0 ] && [ "${HAS_RWOM}" -eq 0 ]; then
            echo "❌ Error: --vanilla_policy_judge requires --gt_rollout or --rwom."; exit 1
        fi
        if [ "${RUN_RAG_POLICY}" -eq 1 ] || [ "${RUN_RAG_JUDGE}" -eq 1 ]; then
            echo "❌ Error: --vanilla_policy_judge cannot be combined with --rag_policy or --rag_judge."; exit 1
        fi
        RUN_POLICY_JUDGE=1
    fi
    if _has_py_flag "--webdreamer"; then
        if [ "${HAS_RWOM}" -eq 1 ] || [ "${HAS_GT_ROLLOUT}" -eq 1 ] || [ "${RUN_POLICY_ONLY}" -eq 1 ] \
           || [ "${RUN_RAG_POLICY}" -eq 1 ] || [ "${RUN_RAG_JUDGE}" -eq 1 ]; then
            echo "❌ Error: --webdreamer cannot be combined with --rwom, --gt_rollout, --policy_only or tutorial flags."; exit 1
        fi
        RUN_POLICY_JUDGE=1
        echo "🧪 Mode: webdreamer (policy candidates + world-model imagination + value scoring, no tutorial)."
    fi
    if [ "${HAS_RWOM}" -eq 1 ]; then
        if [ "${RUN_RAG_JUDGE}" -eq 0 ] && [ "${HAS_VANILLA_POLICY_JUDGE}" -eq 0 ]; then
            RUN_RAG_JUDGE=1
            echo "🧪 R-WoM: auto-enabling --rag_judge (tutorial in R-WoM rollout/ranker)."
        fi
    fi
    if [ "${HAS_GT_ROLLOUT}" -eq 1 ]; then
        export ENABLE_SNAPSHOTS=1
        export OSWORLD_SAVE_INIT_STATE=0
        CPU_CORES="${CPU_CORES:-2}"
        export CPU_CORES
        # Respect RAM_SIZE from the caller environment; otherwise fall back to default.
        if [ -z "${RAM_SIZE:-}" ]; then
            RAM_SIZE="$("$PYTHON_BIN" -c "from desktop_env.providers.base import GT_ROLLOUT_RAM_SIZE; print(GT_ROLLOUT_RAM_SIZE)" 2>/dev/null)" || RAM_SIZE="4G"
        fi
        export RAM_SIZE
        _clear_stale_gt_rollout_mode_env
        # GT-Rollout implies --rag_judge by default, unless vanilla selection
        # was requested. Python then applies the matching no-RAG mode defaults.
        if [ "${RUN_RAG_JUDGE}" -eq 0 ] && [ "${HAS_VANILLA_POLICY_JUDGE}" -eq 0 ]; then
            RUN_RAG_JUDGE=1
            RUN_POLICY_JUDGE=1
            echo "🔬 GT-Rollout: auto-enabling --rag_judge (tutorial in GT judge)."
        fi
        echo "🔬 GT-Rollout enabled: ENABLE_SNAPSHOTS=1, RAM_SIZE=${RAM_SIZE}, CPU_CORES=${CPU_CORES}"

        # Preflight every Singularity VM host independently. Each host has its
        # own Slurm cgroup and /dev/shm capacity; aggregating counts across
        # hosts or probing only the launcher gives the wrong launch decision.
        local -A _preflight_host_counts=()
        local -a _preflight_hosts=()
        local _host_spec _spec_host _spec_count _canonical_host
        local _requested_host_n _effective_host_workers _safe_host_n
        local _memory_preflight_failed=0
        local _inherited_reservation="${GT_ROLLOUT_INHERITED_RESERVATION:-0}"
        local _prevalidated_child="${GT_ROLLOUT_PREVALIDATED_CHILD:-0}"
        local _preflight_auto_fit="${GT_ROLLOUT_PREFLIGHT_AUTO_FIT:-0}"
        for _host_spec in "${SINGULARITY_HOST_SPECS[@]}"; do
            _spec_host="${_host_spec%%:*}"
            _spec_count="${_host_spec##*:}"
            _canonical_host="$(printf '%s' "$_spec_host" | tr '[:upper:]' '[:lower:]')"
            if _gt_preflight_is_local_host "$_canonical_host"; then
                _canonical_host="local"
            fi
            if [[ -z "${_preflight_host_counts[$_canonical_host]+x}" ]]; then
                _preflight_hosts+=("$_canonical_host")
                _preflight_host_counts["$_canonical_host"]=0
            fi
            _preflight_host_counts["$_canonical_host"]=$((
                _preflight_host_counts["$_canonical_host"] + _spec_count
            ))
        done

        # Explicit singularity:N uses the default Singularity host but has no
        # host shorthand entry. Count only those slots, not mixed docker/AWS
        # slots included in NUM_ENVS.
        if [ ${#_preflight_hosts[@]} -eq 0 ] && [ ${#PROVIDERS_ARGS[@]} -gt 0 ]; then
            _spec_count=0
            for _host_spec in "${PROVIDERS_ARGS[@]}"; do
                if [ "${_host_spec%%:*}" = "singularity" ]; then
                    _spec_count=$((_spec_count + ${_host_spec##*:}))
                fi
            done
            if [ "$_spec_count" -gt 0 ]; then
                _canonical_host="${SINGULARITY_SSH_VM_HOST:-${SINGULARITY_REMOTE_HOST:-local}}"
                _canonical_host="$(printf '%s' "$_canonical_host" | tr '[:upper:]' '[:lower:]')"
                if _gt_preflight_is_local_host "$_canonical_host"; then
                    _canonical_host="local"
                fi
                _preflight_hosts+=("$_canonical_host")
                _preflight_host_counts["$_canonical_host"]="$_spec_count"
            fi
        fi

        # Legacy --provider_name singularity --num_envs path has neither host
        # specs nor PROVIDERS_ARGS.
        if [ ${#_preflight_hosts[@]} -eq 0 ] && \
                [ ${#PROVIDERS_ARGS[@]} -eq 0 ] && \
                [ "${PROVIDER_NAME:-}" = "singularity" ] && \
                [ "${NUM_ENVS:-0}" -gt 0 ]; then
            _canonical_host="${SINGULARITY_SSH_VM_HOST:-${SINGULARITY_REMOTE_HOST:-local}}"
            _canonical_host="$(printf '%s' "$_canonical_host" | tr '[:upper:]' '[:lower:]')"
            if _gt_preflight_is_local_host "$_canonical_host"; then
                _canonical_host="local"
            fi
            _preflight_hosts+=("$_canonical_host")
            _preflight_host_counts["$_canonical_host"]="${NUM_ENVS}"
        fi

        if [ "$_inherited_reservation" = "1" ]; then
            if [ "${#_preflight_hosts[@]}" -ne 1 ]; then
                echo "❌ GT-rollout inherited reservation requires exactly one Singularity host."
                _memory_preflight_failed=1
            elif ! _gt_validate_inherited_host_reservations "${_preflight_hosts[0]}"; then
                _memory_preflight_failed=1
            fi
        fi
        if [ "$_prevalidated_child" = "1" ] && [ "$_inherited_reservation" != "1" ]; then
            echo "❌ GT-rollout prevalidated-child mode requires an inherited reservation."
            _memory_preflight_failed=1
        fi

        # The batch parent owns the reservation while the aggregate probe runs.
        # That probe still performs the full detailed memory check with
        # auto-fit disabled. Only a child marked prevalidated skips the repeat
        # probe after validating the inherited lock FD above.
        if [ "$_inherited_reservation" = "1" ]; then
            _preflight_auto_fit=0
        fi
        if [ "$_memory_preflight_failed" -eq 0 ] && [ "$_prevalidated_child" != "1" ]; then
            # Acquire every host in canonical sort order before any point-in-time
            # probe. This avoids cross-run races and multi-host lock-order deadlocks.
            # Parallel workers within this run share the held reservation.
            if [ "$_inherited_reservation" != "1" ] && \
                    ! _gt_acquire_host_capacity_reservations "${_preflight_hosts[@]}"; then
                exit 1
            fi

            for _canonical_host in "${_preflight_hosts[@]}"; do
                _requested_host_n="${_preflight_host_counts[$_canonical_host]}"
                _effective_host_workers="$_requested_host_n"
                while [ "$_effective_host_workers" -gt 0 ]; do
                    if _gt_preflight_check_singularity_host \
                            "$_canonical_host" "$_effective_host_workers"; then
                        break
                    fi

                    _safe_host_n="${GT_PREFLIGHT_MAX_SAFE_WORKERS:-0}"
                    if [ "$_preflight_auto_fit" != "1" ] || \
                            [ "${GT_PREFLIGHT_SAFE_WORKERS_KNOWN:-0}" != "1" ] || \
                            ! [[ "$_safe_host_n" =~ ^[0-9]+$ ]] || \
                            [ "$_safe_host_n" -ge "$_effective_host_workers" ]; then
                        _memory_preflight_failed=1
                        break
                    fi
                    if ! _gt_preflight_apply_host_worker_limit \
                            "$_canonical_host" "$_effective_host_workers" "$_safe_host_n"; then
                        echo "❌ Preflight [${_canonical_host}]: computed safe worker count ${_safe_host_n}, but could not update provider specs."
                        _memory_preflight_failed=1
                        break
                    fi

                    echo "📉 Preflight [${_canonical_host}]: auto-fitting requested workers ${_effective_host_workers} -> ${_safe_host_n}; command will continue."
                    _effective_host_workers="$_safe_host_n"
                    _preflight_host_counts["$_canonical_host"]="$_safe_host_n"
                done
            done
        fi
        if [ ${#_preflight_hosts[@]} -gt 0 ] && [ "${NUM_ENVS:-0}" -le 0 ]; then
            echo "❌ Preflight: no provider workers fit current memory limits."
            _memory_preflight_failed=1
        fi
        if [ "$_memory_preflight_failed" -ne 0 ]; then
            exit 1
        fi
    fi

    if [ "${RUN_RAG_JUDGE}" -eq 1 ] && [ "${HAS_RWOM}" -eq 0 ]; then
        RUN_POLICY_JUDGE=1
    fi

    # Validate mutually exclusive modes and build MODE_ARGS
    MODE_ARGS=()
    if [ "${RUN_POLICY_ONLY}" -eq 1 ]; then
        if [ "${RUN_POLICY_JUDGE}" -eq 1 ]; then
            echo "❌ Error: --policy_only and --policy_judge are mutually exclusive."; exit 1
        fi
        if [ "${HAS_RWOM}" -eq 1 ]; then
            echo "❌ Error: --policy_only cannot be combined with --rwom."; exit 1
        fi
        if [ "${HAS_GT_ROLLOUT}" -eq 1 ]; then
            echo "❌ Error: --policy_only cannot be combined with --gt_rollout."; exit 1
        fi
        MODE_ARGS+=(--policy_only)
        if [ "${RUN_RAG_POLICY}" -eq 1 ]; then
            MODE_ARGS+=(--rag_policy)
            echo "🧪 Mode: rag_policy + policy_only (tutorial in policy, no judge)."
        else
            echo "🧪 Mode: policy_only (planner-only, no judge)."
        fi
        if _has_py_flag "--add_fail_done" || _has_py_flag "--add_done_fail"; then
            echo "ℹ️ --policy_only mode: ignoring --add_done_fail/--add_fail_done (no judge/ranker)."
        fi
    fi

    if [ "${RUN_POLICY_JUDGE}" -eq 1 ]; then
        if [ "${HAS_RWOM}" -eq 1 ] && [ "${HAS_VANILLA_POLICY_JUDGE}" -eq 0 ]; then
            echo "❌ Error: --policy_judge cannot be combined with --rwom."; exit 1
        fi
        MODE_ARGS+=(--policy_judge)
        [ "${RUN_RAG_POLICY}" -eq 1 ] && MODE_ARGS+=(--rag_policy)
        [ "${RUN_RAG_JUDGE}" -eq 1 ] && MODE_ARGS+=(--rag_judge)
        if [ "${HAS_RWOM}" -eq 0 ] && ! _has_py_flag "--webdreamer"; then
            if [ "${RUN_RAG_POLICY}" -eq 1 ] && [ "${RUN_RAG_JUDGE}" -eq 1 ]; then
                echo "🧪 Mode: rag_policy + rag_judge (tutorial in policy and judge)."
            elif [ "${RUN_RAG_POLICY}" -eq 1 ]; then
                echo "🧪 Mode: policy_judge + rag_policy (tutorial in policy only)."
            elif [ "${RUN_RAG_JUDGE}" -eq 1 ]; then
                echo "🧪 Mode: rag_judge (tutorial in judge)."
            else
                echo "🧪 Mode: policy_judge (vanilla policy + judge, no tutorial)."
            fi
        fi
    fi

    if [ "${HAS_RWOM}" -eq 1 ]; then
        if [ "${HAS_VANILLA_POLICY_JUDGE}" -eq 1 ]; then
            echo "🧪 Mode: rwom + vanilla_policy_judge (world-model rollouts + policy judge, no tutorial)."
        elif [ "${RUN_RAG_POLICY}" -eq 1 ]; then
            echo "🧪 Mode: rwom + rag_policy + rag_judge (tutorial in policy and R-WoM rollout/ranker)."
        else
            echo "🧪 Mode: rwom + rag_judge (tutorial in R-WoM rollout/ranker)."
        fi
    fi
}

# --- Unified Python invocation --------------------------------------------

_RUN_DIR_FILE_OWNED=1
if [ -n "${OSWORLD_RUN_DIR_FILE:-}" ]; then
    _RUN_DIR_FILE="$OSWORLD_RUN_DIR_FILE"
    _RUN_DIR_FILE_OWNED=0
else
    _RUN_DIR_FILE=$(mktemp /tmp/run_dir.XXXXXX)
fi
GTA_PYTHON_PID=""
GTA_PYTHON_PGID=""
GTA_PYTHON_OWNS_PGID=0

_run_python() {
    local _status _errexit_was_set=0 _path_to_vm_args=() _python_cmd=()
    CLEANUP_INSTANCES_THIS_RUN=1
    if [ -n "${PATH_TO_VM_ARG:-}" ]; then
        # Legacy PATH_TO_VM_ARG intentionally contains a flag/value pair.
        _path_to_vm_args=( $PATH_TO_VM_ARG )
    fi
    _python_cmd=(
        "$PYTHON_BIN" "$PARENT_DIR/scripts/python/run_multienv_gta1.py"
        --headless \
        --observation_type screenshot \
        --planner_model "$PLANNER_MODEL" \
        "$@" \
        --result_dir "$RESULT_DIR" \
        --test_all_meta_path "$TEST_META_PATH" \
        "${MAX_STEPS_ARGS[@]}" \
        "${PROVIDER_PYTHON_ARGS[@]}" \
        --region "$REGION" \
        --client_password "$CLIENT_PASSWORD" \
        "${_path_to_vm_args[@]}" \
        "${MODE_ARGS[@]}" \
        "${RAG_ARGS[@]}" \
        "${ZOOM_IN_ARGS[@]}" \
        "${PYTHON_EXTRA_ARGS[@]}"
    )

    _gta_note_vm_launch_started
    if command -v setsid >/dev/null 2>&1; then
        RUN_DIR_FILE="$_RUN_DIR_FILE" setsid "${_python_cmd[@]}" &
        GTA_PYTHON_OWNS_PGID=1
    else
        RUN_DIR_FILE="$_RUN_DIR_FILE" "${_python_cmd[@]}" &
        GTA_PYTHON_OWNS_PGID=0
    fi
    GTA_PYTHON_PID=$!
    GTA_PYTHON_PGID="$(ps -o pgid= -p "$GTA_PYTHON_PID" 2>/dev/null | tr -d '[:space:]' || true)"
    [ -n "$GTA_PYTHON_PGID" ] || GTA_PYTHON_PGID="$GTA_PYTHON_PID"

    case $- in
        *e*) _errexit_was_set=1; set +e ;;
    esac
    wait "$GTA_PYTHON_PID"
    _status=$?
    [ "$_errexit_was_set" -eq 1 ] && set -e

    GTA_PYTHON_PID=""
    GTA_PYTHON_PGID=""
    GTA_PYTHON_OWNS_PGID=0

    # Capture run_dir written by Python for cleanup.
    if [ -s "$_RUN_DIR_FILE" ]; then
        _CURRENT_RUN_DIR=$(cat "$_RUN_DIR_FILE")
    fi
    return "$_status"
}

# --- Stagger / jitter args builder ----------------------------------------

_build_stagger_jitter_args() {
    STAGGER_ARGS=()
    if [ -n "$STAGGER_START_SECONDS" ] && [ "${STAGGER_START_SECONDS:-0}" != "0" ]; then
        STAGGER_ARGS=(--stagger_start_seconds "$STAGGER_START_SECONDS")
    fi

    PLANNER_JITTER_ARGS=()
    if [ "${NUM_ENVS:-1}" -gt 1 ] && [ "${PLANNER_JITTER_SECONDS:-0}" != "0" ]; then
        PLANNER_JITTER_SECONDS="${PLANNER_JITTER_SECONDS:-${GTA1_PLANNER_JITTER_SECONDS:-0}}"
        PLANNER_JITTER_ARGS=(--planner_jitter_seconds "$PLANNER_JITTER_SECONDS")
    fi
}

_set_qwen_planner_model() {
    local _default_model="$1"
    if [ "${MODEL_EXPLICIT:-0}" = "1" ] && [ "${MODEL_LOWER:-}" != "qwen" ]; then
        PLANNER_MODEL="$_default_model"
    else
        PLANNER_MODEL=${PLANNER_MODEL:-$_default_model}
    fi
}

_resolve_qwen_planner_model() {
    MODEL_LOWER="$(printf '%s' "$MODEL" | tr '[:upper:]' '[:lower:]')"
    if [[ "$MODEL_LOWER" == *"3.8"* ]] || [[ "$MODEL_LOWER" == *"qwen38"* ]]; then
        # Qwen3.8 has one dense size (27B); FP8 is the default so policy +
        # grounding fit on a single 80G GPU. "bf16" in --model selects the
        # unquantized checkpoint.
        if [[ "$MODEL_LOWER" == *"bf16"* ]]; then
            _set_qwen_planner_model "Qwen/Qwen3.8-27B"
        else
            _set_qwen_planner_model "Qwen/Qwen3.8-27B-FP8"
        fi
    elif [[ "$MODEL_LOWER" == *"35vl"* ]] || [[ "$MODEL_LOWER" == *"35-vl"* ]] || [[ "$MODEL_LOWER" == *"3.5"* ]] || [[ "$MODEL_LOWER" == *"qwen35"* ]]; then
        if [[ "$MODEL_LOWER" == *"27b"* ]]; then
            _set_qwen_planner_model "Qwen/Qwen3.5-27B"
        else
            _set_qwen_planner_model "Qwen/Qwen3.5-VL-8B-Instruct"
        fi
    elif [[ "$MODEL_LOWER" == *"72b"* ]]; then
        _set_qwen_planner_model "Qwen/Qwen2.5-VL-72B-Instruct"
    elif [[ "$MODEL_LOWER" == *"32b"* && "$MODEL_LOWER" == *"awq"* ]]; then
        _set_qwen_planner_model "QuantTrio/Qwen3-VL-32B-Instruct-AWQ"
    elif [[ "$MODEL_LOWER" == *"30b"* && "$MODEL_LOWER" == *"awq"* ]]; then
        _set_qwen_planner_model "QuantTrio/Qwen3-VL-30B-A3B-Instruct-AWQ"
    elif [[ "$MODEL_LOWER" == *"32b"* ]]; then
        _set_qwen_planner_model "Qwen/Qwen3-VL-32B-Instruct-FP8"
    elif [[ "$MODEL_LOWER" == *"30b"* ]]; then
        _set_qwen_planner_model "Qwen/Qwen3-VL-30B-A3B-Instruct"
    elif [[ "$MODEL_LOWER" == *"7b"* ]]; then
        _set_qwen_planner_model "Qwen/Qwen3-VL-8B-Instruct"
    elif [[ "$MODEL_LOWER" == *"8b"* ]]; then
        _set_qwen_planner_model "Qwen/Qwen3-VL-8B-Instruct"
    else
        _set_qwen_planner_model "Qwen/Qwen3-VL-8B-Instruct"
    fi
}

_PRECHECKED_PLANNER_MODEL=""
_PRECHECKED_PLANNER_MODEL_READY=0
_precheck_explicit_qwen_model_mismatch() {
    [ "${OSWORLD_BATCH_STRICT_MODEL_MISMATCH:-0}" = "1" ] || return 0
    [ "${MODEL_EXPLICIT:-0}" = "1" ] || return 0
    if [ -n "${REUSE_ACTIONS_FROM:-}" ] && ! _has_py_flag "--reuse_actions_allow_live_fallback"; then
        return 0
    fi

    local _model_lower
    _model_lower="$(printf '%s' "$MODEL" | tr '[:upper:]' '[:lower:]')"
    [[ "$_model_lower" == *"qwen"* ]] || return 0

    _resolve_qwen_planner_model
    local _port="${PLANNER_PORT:-8000}"
    _wait_for_vllm "Planner" "$_port" "${VLLM_WAIT_MAX_SEC:-600}" "${VLLM_WAIT_INTERVAL:-10}"
    _PRECHECKED_PLANNER_MODEL="$(_detect_vllm_model "Planner" "$_port")"
    if [ -n "$_PRECHECKED_PLANNER_MODEL" ]; then
        _PRECHECKED_PLANNER_MODEL_READY=1
        if [ "$_PRECHECKED_PLANNER_MODEL" != "$PLANNER_MODEL" ]; then
            echo "⏭️  Auto-skip: explicit planner model '$PLANNER_MODEL' does not match served model '$_PRECHECKED_PLANNER_MODEL'; no evaluation launched."
            exit 0
        fi
    fi
}

# ===========================================================================
# Argument parsing
# ===========================================================================

MODEL=""
MODEL_EXPLICIT=0
NUM_ENVS=""
PLANNER_PORT=""
PROVIDERS_ARGS=()
JUDGE_PORT=""
JUDGE_SEPARATE_VLLM=0
RUN_RAG_POLICY=0
RUN_RAG_JUDGE=0
RUN_POLICY_ONLY=0
RUN_POLICY_JUDGE=0
RUN_VANILLA_POLICY_JUDGE=0
RUN_ZOOM_IN=0
REMAINING=()
i=1
while [ $i -le $# ]; do
    arg="${!i}"
    if [ "$arg" == "--help" ] || [ "$arg" == "-h" ]; then
        _usage
        exit 0
    elif [ "$arg" == "--model" ]; then
        MODEL_EXPLICIT=1
        ((i++)); [ $i -le $# ] && MODEL="${!i}" && ((i++))
        # Unquoted "qwen 7b/8b/72b/32b": consume size so it isn't passed to Python
        if [ "$MODEL" = "qwen" ] && [ $i -le $# ] && [[ "${!i}" =~ ^(7|8|72|32)[bB]$ ]]; then
            MODEL="qwen ${!i}"
            ((i++))
        fi
    elif [ "$arg" == "--num_envs" ]; then
        ((i++)); [ $i -le $# ] && NUM_ENVS="${!i}" && ((i++))
    elif [ "$arg" == "--port" ]; then
        ((i++)); [ $i -le $# ] && PLANNER_PORT="${!i}" && ((i++))
    elif [ "$arg" == "--judge_port" ]; then
        ((i++)); [ $i -le $# ] && JUDGE_PORT="${!i}" && ((i++))
    elif [ "$arg" == "--judge_seperate_vllm" ]; then
        [ -z "$JUDGE_PORT" ] && JUDGE_PORT="8003"
        JUDGE_SEPARATE_VLLM=1; ((i++))
    elif [ "$arg" == "--rag_policy" ]; then
        RUN_RAG_POLICY=1; ((i++))
    elif [ "$arg" == "--rag_judge" ]; then
        RUN_RAG_JUDGE=1; ((i++))
    elif [ "$arg" == "--policy_only" ] || [ "$arg" == "--vannila" ] || [ "$arg" == "--vanilla" ]; then
        RUN_POLICY_ONLY=1; ((i++))
    elif [ "$arg" == "--setup_only" ]; then
        # Setup-only sweep: run env.reset and capture post_setup.png per task,
        # skip the agent loop entirely. Implies policy_only so mode validation
        # passes; the agent is created but worker_task short-circuits.
        RUN_POLICY_ONLY=1
        REMAINING+=(--setup_only)
        # Skip the 60s post-VM-boot agent-server warm-up wait + auto-resize.
        # Setup-only probes once and tears down, so the long warm-up is wasted.
        export SETUP_CONNECT_INITIAL_DELAY="${SETUP_CONNECT_INITIAL_DELAY:-5}"
        export OSWORLD_AUTO_EXPAND_ROOT_FS="${OSWORLD_AUTO_EXPAND_ROOT_FS:-0}"
        ((i++))
    elif [ "$arg" == "--policy_judge" ] || [ "$arg" == "--judge" ]; then
        RUN_POLICY_JUDGE=1; ((i++))
    elif [ "$arg" == "--vanilla_policy_judge" ]; then
        RUN_VANILLA_POLICY_JUDGE=1
        RUN_POLICY_JUDGE=1
        REMAINING+=(--vanilla_policy_judge)
        ((i++))
    elif [ "$arg" == "--zoom_in" ]; then
        RUN_ZOOM_IN=1; ((i++))
    elif [ "$arg" == "--reuse_actions_from" ]; then
        ((i++)); [ $i -le $# ] && REUSE_ACTIONS_FROM="${!i}" && ((i++))
    elif [ "$arg" == "--providers" ]; then
        ((i++))
        while [ $i -le $# ]; do
            _next="${!i}"
            if [[ "$_next" == --* ]]; then break; fi
            PROVIDERS_ARGS+=("$_next")
            ((i++))
        done
    else
        REMAINING+=("$arg"); ((i++))
    fi
done

PYTHON_EXTRA_ARGS=("${REMAINING[@]}")

# ===========================================================================
# Resolution: providers, mode, model validation
# ===========================================================================

_normalize_providers
_precheck_explicit_qwen_model_mismatch

# ScienceBoard Lean eval runs `lake build` on `import Mathlib`; below 5G the
# guest thrashes (77 s at 5G, >8 min at 3.5GB) and the 240 s eval request times
# out. Raise a lower RAM_SIZE here, before the memory preflight in
# _resolve_mode reads it.
case "$(printf '%s' "${DATASET:-}" | tr '[:upper:]' '[:lower:]')" in
    scienceboard|science_board|science-board)
        if [ -n "${RAM_SIZE:-}" ] && ! PYTHONPATH="$PARENT_DIR" "$PYTHON_BIN" -c \
            'import sys; from desktop_env.providers.singularity.launch import _parse_memory_size_mb as p; sys.exit(not (p(sys.argv[1]) or 0) >= 5120)' \
            "$RAM_SIZE"; then
            echo "⚠️ ScienceBoard: RAM_SIZE=$RAM_SIZE is below 5G (Lean eval thrashes); using RAM_SIZE=5G."
            export RAM_SIZE=5G
        fi
        ;;
esac
_resolve_mode

if [ "${GT_ROLLOUT_PREFLIGHT_ONLY:-0}" = "1" ]; then
    echo "✅ GT-rollout aggregate preflight passed; no evaluation launched."
    exit 0
fi

if [ -z "$MODEL" ]; then
    # Auto-detect model from vLLM planner server.
    # Wait for vLLM to be reachable first (same budget as when --model is set),
    # so starting the server and the eval in parallel works without needing
    # --model explicitly.
    _AUTO_PORT=${PLANNER_PORT:-8000}
    echo "🔍 No --model specified; will auto-detect from vLLM at port $_AUTO_PORT..."
    _wait_for_vllm "Planner" "$_AUTO_PORT" "${VLLM_WAIT_MAX_SEC:-600}" "${VLLM_WAIT_INTERVAL:-10}"
    _AUTO_DETECTED="$(_detect_vllm_model "Planner" "$_AUTO_PORT")"
    if [ -n "$_AUTO_DETECTED" ]; then
        MODEL="$(_infer_model_family "$_AUTO_DETECTED")"
        if [ -n "$MODEL" ]; then
            echo "✓ Auto-detected model family: '$MODEL' (from '$_AUTO_DETECTED')"
        else
            echo "❌ Error: detected vLLM model '$_AUTO_DETECTED' but could not map to a known family (qwen/gemma4/opencua)."
            echo "   Please specify --model explicitly."
            exit 1
        fi
    else
        echo "❌ Error: --model not specified; vLLM on port $_AUTO_PORT responded but did not return a parseable model id."
        echo "   Please specify --model explicitly."
        exit 1
    fi
fi

NUM_ENVS=${NUM_ENVS:-4}

# ===========================================================================
# Build Python arg arrays
# ===========================================================================

RAG_ARGS=()
[ "${RUN_RAG_POLICY}" -eq 1 ] && RAG_ARGS+=(--rag_policy)
[ "${RUN_RAG_JUDGE}" -eq 1 ] && RAG_ARGS+=(--rag_judge)

ZOOM_IN_ARGS=()
if [ "${RUN_ZOOM_IN}" -eq 1 ]; then
    ZOOM_IN_ARGS=(--zoom_in)
    echo "🔍 Zoom-in (ReGround) enabled: grounding will use 2-pass strategy."
fi

if [ -n "${REUSE_ACTIONS_FROM:-}" ]; then
    PYTHON_EXTRA_ARGS+=(--reuse_actions_from "$REUSE_ACTIONS_FROM")
fi

# Debug mode: num_envs == 1
DEBUG_MODE=0
if [ "$NUM_ENVS" == "1" ] && [ "${OSWORLD_BATCH_FORCE_PRODUCTION_METADATA:-0}" != "1" ]; then
    DEBUG_MODE=1
fi
export OSWORLD_DEBUG_MODE="$DEBUG_MODE"

# Pin every worker to the shared HF asset cache so the same files are not
# re-downloaded into per-pid session_* dirs on every run.
# Pre-populate with: python scripts/precache_hf_files.py --cache_namespace shared
export OSWORLD_CACHE_NAMESPACE="${OSWORLD_CACHE_NAMESPACE:-shared}"

# Use QMP snapshot commands by default when the provider exposes QMP.
# Set OSWORLD_QMP_SNAPSHOTS=0 to force the legacy HMP monitor path.
export OSWORLD_QMP_SNAPSHOTS="${OSWORLD_QMP_SNAPSHOTS:-1}"
if [ "${HAS_GT_ROLLOUT:-0}" -eq 1 ] && [ "${OSWORLD_QMP_SNAPSHOTS}" != "0" ]; then
    _qga_default="${OSWORLD_ENABLE_QGA:-1}"
    if [[ "${_qga_default,,}" == "0" || "${_qga_default,,}" == "false" || "${_qga_default,,}" == "no" || "${_qga_default,,}" == "off" ]]; then
        echo "🔬 GT-Rollout QMP snapshots enabled; QGA hot path disabled by OSWORLD_ENABLE_QGA=${OSWORLD_ENABLE_QGA}."
    else
        export OSWORLD_ENABLE_QGA="${OSWORLD_ENABLE_QGA:-1}"
        export OSWORLD_QGA_HOT_PATH="${OSWORLD_QGA_HOT_PATH:-1}"
        export OSWORLD_QGA_EXECUTE_FIRST="${OSWORLD_QGA_EXECUTE_FIRST:-1}"
        export OSWORLD_QGA_STRICT="${OSWORLD_QGA_STRICT:-1}"
        export OSWORLD_CPLUS_HOST_HEALTH_FIRST="${OSWORLD_CPLUS_HOST_HEALTH_FIRST:-1}"
        export OSWORLD_QEMU_SCREENSHOT="${OSWORLD_QEMU_SCREENSHOT:-1}"
        export OSWORLD_QEMU_SCREENSHOT_ROLLOUT="${OSWORLD_QEMU_SCREENSHOT_ROLLOUT:-1}"
        export OSWORLD_QEMU_SCREENSHOT_STRICT="${OSWORLD_QEMU_SCREENSHOT_STRICT:-1}"
        export GUEST_SSH_DIAG_IN_QGA_HOT_PATH="${GUEST_SSH_DIAG_IN_QGA_HOT_PATH:-0}"
        echo "🔬 GT-Rollout QMP/QGA hot path enabled: QGA execute/recovery + QEMU screenshots."
    fi
fi

# Per-run artifact dir so concurrent runs of the same task do not clobber
# each other's VM-fetched files. Python sets this from run_name; export
# it beforehand if you want a specific id. If unset, DesktopEnv
# auto-generates under tmp/sessions/.
export OSWORLD_RUN_ID

# Per-process cleanup token. Resumed runs share a result directory, so VM
# cleanup must only target VMs launched by this script invocation.
if [ -z "${OSWORLD_RUN_SESSION_ID:-}" ]; then
    OSWORLD_RUN_SESSION_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
fi
export OSWORLD_RUN_SESSION_ID


# ===========================================================================
# AWS pinned instance logic
# ===========================================================================

REUSE_PINNED_INSTANCE=${REUSE_PINNED_INSTANCE:-0}
PATH_TO_VM_ARG=${PATH_TO_VM_ARG:-""}

if [ "${PROVIDER_NAME:-aws}" = "aws" ]; then
    # In debug mode, if pinned instance is missing/not runnable, clear it
    if [ "${DEBUG_MODE}" -eq 1 ] && [ -n "${AWS_PINNED_INSTANCE_ID:-}" ]; then
        REGION_FOR_CHECK="${AWS_REGION:-us-west-2}"
        STATE=""
        STATE=$(aws ec2 describe-instances --instance-ids "$AWS_PINNED_INSTANCE_ID" --region "$REGION_FOR_CHECK" --query 'Reservations[0].Instances[0].State.Name' --output text 2>/dev/null) || true
        if [ -z "$STATE" ] || [ "$STATE" = "None" ] || [ "$STATE" = "terminated" ] || [ "$STATE" = "shutting-down" ]; then
            echo "🧷 Pinned instance ${AWS_PINNED_INSTANCE_ID} not found or not runnable (state=${STATE:-unknown}); clearing (will launch new one below)."
            ENV_FILE="${GTA_LOADED_ENV_FILE:-$PARENT_DIR/.env}"
            if [ -f "$ENV_FILE" ] && grep -q '^AWS_PINNED_INSTANCE_ID=' "$ENV_FILE" 2>/dev/null; then
                sed -i.bak "s/^AWS_PINNED_INSTANCE_ID=.*/AWS_PINNED_INSTANCE_ID=/" "$ENV_FILE" 2>/dev/null && rm -f "${ENV_FILE}.bak" 2>/dev/null || true
            fi
            unset AWS_PINNED_INSTANCE_ID
        fi
    fi

    # In debug mode with no pinned instance, launch one and save to .env
    if [ "${DEBUG_MODE}" -eq 1 ] && [ -z "${AWS_PINNED_INSTANCE_ID:-}" ] && [ -x "$PARENT_DIR/launch_aws_instance_only.sh" ]; then
        echo "🧷 Debug mode: no AWS_PINNED_INSTANCE_ID; launching new instance and saving to .env..."
        LAUNCHED_ID=$(cd "$PARENT_DIR" && ./launch_aws_instance_only.sh) || true
        if [ -n "$LAUNCHED_ID" ]; then
            AWS_PINNED_INSTANCE_ID="$LAUNCHED_ID"
            export AWS_PINNED_INSTANCE_ID
            export SETUP_CONNECT_INITIAL_DELAY=90
            ENV_FILE="${GTA_LOADED_ENV_FILE:-$PARENT_DIR/.env}"
            if [ -f "$ENV_FILE" ]; then
                if grep -q '^AWS_PINNED_INSTANCE_ID=' "$ENV_FILE" 2>/dev/null; then
                    sed -i.bak "s/^AWS_PINNED_INSTANCE_ID=.*/AWS_PINNED_INSTANCE_ID=$LAUNCHED_ID/" "$ENV_FILE" && rm -f "${ENV_FILE}.bak"
                else
                    echo "AWS_PINNED_INSTANCE_ID=$LAUNCHED_ID" >> "$ENV_FILE"
                fi
                echo "🧷 Pinned instance set: $AWS_PINNED_INSTANCE_ID (saved to .env)"
            fi
        fi
    fi

    # Only honor pinned instance reuse in debug mode
    if [ "${DEBUG_MODE}" -eq 1 ] && [ -n "${AWS_PINNED_INSTANCE_ID:-}" ]; then
        REUSE_PINNED_INSTANCE=1
        PATH_TO_VM_ARG="--path_to_vm $AWS_PINNED_INSTANCE_ID"
        echo "🧷 Debug mode: using pinned AWS instance: ${AWS_PINNED_INSTANCE_ID}"
    fi
fi

# ===========================================================================
# Cleanup handler and watchdog
# ===========================================================================

__CLEANUP_DONE=0
_CURRENT_RUN_DIR=""
_gta_pid_done() {
    local _pid="$1" _state
    [ -n "$_pid" ] || return 0
    [ -e "/proc/$_pid" ] || return 0
    if [ -r "/proc/$_pid/stat" ]; then
        _state="$(awk '{print $3}' "/proc/$_pid/stat" 2>/dev/null || true)"
        [ "$_state" = "Z" ] && return 0
    fi
    return 1
}

_gta_signal_python() {
    local _sig="$1"
    if [ -n "${GTA_PYTHON_PGID:-}" ] && [ "${GTA_PYTHON_OWNS_PGID:-0}" -eq 1 ]; then
        kill "-$_sig" "-$GTA_PYTHON_PGID" 2>/dev/null || true
    fi
    if [ -n "${GTA_PYTHON_PID:-}" ]; then
        kill "-$_sig" "$GTA_PYTHON_PID" 2>/dev/null || true
    fi
}

_gta_stop_python() {
    local _timeout _elapsed=0
    [ -n "${GTA_PYTHON_PID:-}" ] || return 0
    _gta_pid_done "$GTA_PYTHON_PID" && return 0

    echo "🧹 Stopping run_multienv_gta1.py process tree..."
    _gta_signal_python TERM

    _timeout="${OSWORLD_RUN_GTA_PYTHON_TERM_TIMEOUT_SEC:-10}"
    [[ "$_timeout" =~ ^[0-9]+$ ]] || _timeout=10
    while [ "$_elapsed" -lt "$_timeout" ]; do
        _gta_pid_done "$GTA_PYTHON_PID" && break
        sleep 1
        _elapsed=$((_elapsed + 1))
    done

    if ! _gta_pid_done "$GTA_PYTHON_PID"; then
        echo "⚠️  Python process $GTA_PYTHON_PID still alive after ${_timeout}s — SIGKILL."
        _gta_signal_python KILL
    fi
    wait "$GTA_PYTHON_PID" 2>/dev/null || true
}

_gta_mark_run_inactive() {
    local _run_dir="$1" _session_id="${2:-}" _cmd=()
    [ -n "$_run_dir" ] && [ -d "$_run_dir" ] || return 0

    _cmd=(
        "$PYTHON_BIN" -m gta1.session_cleanup
        "$_run_dir"
        --clear-worker-markers
    )
    if [ -n "$_session_id" ]; then
        _cmd+=(--session-id "$_session_id")
    fi
    PYTHONPATH="$PARENT_DIR/scripts/python:$PARENT_DIR${PYTHONPATH:+:$PYTHONPATH}" \
        "${_cmd[@]}" >/dev/null 2>&1 || true
}

_gta_write_marker_file() {
    local _path="${1:-}" _value="${2:-1}"
    [ -n "$_path" ] || return 0
    printf '%s\n' "$_value" > "$_path" 2>/dev/null || true
}

_gta_note_vm_launch_started() {
    _gta_write_marker_file "${OSWORLD_RUN_VM_LAUNCH_STARTED_FILE:-}" "1"
}

_gta_note_cleanup_done() {
    _gta_write_marker_file "${OSWORLD_RUN_CLEANUP_DONE_FILE:-}" "1"
}

cleanup() {
    if [ "${__CLEANUP_DONE}" -ne 0 ]; then return 0; fi
    __CLEANUP_DONE=1
    # A dead tee reader must not end this shell (SIGPIPE, or a failed echo
    # under set -e) before Python and VMs are stopped.
    trap '' PIPE
    set +e

    _gta_stop_python

    if [ "${CLEANUP_INSTANCES_THIS_RUN:-0}" -eq 0 ]; then
        if [ "${_RUN_DIR_FILE_OWNED:-1}" -eq 1 ]; then
            rm -f "${_RUN_DIR_FILE:-}" 2>/dev/null
        fi
        echo "⏭️  Cleanup skipped: this command did not launch an evaluation."
        _gt_release_host_capacity_reservations
        return 0
    fi

    # Read run_dir from temp file if _run_python didn't set it (e.g. early exit)
    if [ -z "$_CURRENT_RUN_DIR" ] && [ -s "${_RUN_DIR_FILE:-}" ]; then
        _CURRENT_RUN_DIR=$(cat "$_RUN_DIR_FILE")
    fi
    if [ "${_RUN_DIR_FILE_OWNED:-1}" -eq 1 ]; then
        rm -f "${_RUN_DIR_FILE:-}" 2>/dev/null
    fi

    _gta_mark_run_inactive "$_CURRENT_RUN_DIR" "${OSWORLD_RUN_SESSION_ID:-}"

    if [ "${REUSE_PINNED_INSTANCE}" -eq 1 ]; then
        echo "🧷 Pinned instance reuse enabled: skipping auto-termination cleanup."
        _gt_release_host_capacity_reservations
        return 0
    fi

    # Session-scoped cleanup: only kill VMs launched by this script invocation.
    if [ -n "${_CURRENT_RUN_DIR:-}" ]; then
        echo "🧹 Run-scoped cleanup: terminating only VMs from this session..."
        "$PARENT_DIR/scripts/terminate_run_vms.sh" "$_CURRENT_RUN_DIR" "${OSWORLD_RUN_SESSION_ID:-}" || true
        _gta_note_cleanup_done
        _gt_release_host_capacity_reservations
        return 0
    fi

    # Early interrupts can happen before Python writes RUN_DIR_FILE. Fall back
    # to the per-run session token so VMs launched during startup are still killed.
    if [ -n "${OSWORLD_RUN_SESSION_ID:-}" ]; then
        echo "🧹 Run-scoped cleanup: no run dir yet; terminating session-tagged local VMs..."
        "$PARENT_DIR/scripts/terminate_run_vms.sh" --session-only "${OSWORLD_RUN_SESSION_ID:-}" || true
        _gta_note_cleanup_done
        _gt_release_host_capacity_reservations
        return 0
    fi

    echo "✅ No VMs launched by this run — nothing to clean up."
    _gt_release_host_capacity_reservations
}

_gta_signal_cleanup() {
    local _status="${1:-130}"
    cleanup
    exit "$_status"
}

trap cleanup EXIT
trap '_gta_signal_cleanup 130' INT
trap '_gta_signal_cleanup 143' TERM HUP
trap '_gta_signal_cleanup 148' TSTP

# Watchdog: if this script is SIGKILL/OOM-killed, traps won't run.
if [ "${REUSE_PINNED_INSTANCE}" -eq 0 ] && [ "${PROVIDER_NAME:-aws}" = "aws" ]; then
    MAIN_PID="$$"
    (
        sleep 2
        while kill -0 "$MAIN_PID" 2>/dev/null; do sleep 10; done
        INSTANCE_IDS_FILE=""
        RESULT_DIR_FOR_CLEANUP="${RESULT_DIR:-./results/OSWorld}"
        if [ -d "$RESULT_DIR_FOR_CLEANUP" ]; then
            INSTANCE_IDS_FILE=$(find "$RESULT_DIR_FOR_CLEANUP" -name "instance_ids.txt" -type f -mmin -60 2>/dev/null | head -1)
        fi
        if [ -n "$INSTANCE_IDS_FILE" ] && [ -f "$INSTANCE_IDS_FILE" ]; then
            INSTANCE_IDS=$(cat "$INSTANCE_IDS_FILE" | grep -v '^$' | tr '\n' ' ')
            if [ -n "$INSTANCE_IDS" ]; then
                REGION_FOR_CLEANUP="${REGION:-us-west-2}"
                for instance_id in $INSTANCE_IDS; do
                    aws ec2 terminate-instances --instance-ids "$instance_id" --region "$REGION_FOR_CLEANUP" 2>/dev/null || true
                done
                for instance_id in $INSTANCE_IDS; do
                    aws ec2 wait instance-terminated --instance-ids "$instance_id" --region "$REGION_FOR_CLEANUP" 2>/dev/null || true
                done
            fi
        else
            "$PARENT_DIR/terminate_all_instances.sh" --wait 2>/dev/null || true
        fi
    ) >/dev/null 2>&1 &
fi

# ===========================================================================
# Pre-run setup: result dir, test meta, defaults
# ===========================================================================

CLEANUP_INSTANCES_THIS_RUN=0

# Dataset selection: DATASET=OSWorld (default) or DATASET=ScienceBoard routes the
# default result dir and task manifest. New launches should prefer
# scripts/bash/run_eval.sh --dataset <name>; this stays for compatibility.
DATASET="${DATASET:-OSWorld}"
DATASET_KEY="$(printf '%s' "$DATASET" | tr '[:upper:]' '[:lower:]')"
case "$DATASET_KEY" in
    osworld)
        DEFAULT_RESULT_DIR="./results/OSWorld"
        DEFAULT_TEST_META_PATH="evaluation_examples/test_all.json"
        ;;
    scienceboard|science_board|science-board)
        DEFAULT_RESULT_DIR="./results/ScienceBoard"
        DEFAULT_TEST_META_PATH="ScienceBoard/tasks"
        # Python defaults to --dataset osworld (OSWorld env, no answer action).
        _has_py_flag --dataset || PYTHON_EXTRA_ARGS+=(--dataset scienceboard)
        ;;
    *)
        echo "Error: unknown DATASET=$DATASET. Expected OSWorld or ScienceBoard." >&2
        exit 2
        ;;
esac

RESULT_DIR=${RESULT_DIR:-"$DEFAULT_RESULT_DIR"}
TEST_META_PATH=${TEST_META_PATH:-"$DEFAULT_TEST_META_PATH"}

# In debug mode (num_envs=1), use examples_debug.json (OSWorld only)
if [ "${DEBUG_MODE}" -eq 1 ] && [ "$DATASET_KEY" = osworld ]; then
    DEBUG_META="$PARENT_DIR/evaluation_examples/examples_debug.json"
    if [ -f "$DEBUG_META" ]; then
        TEST_META_PATH="evaluation_examples/examples_debug.json"
        echo "🔬 Debug mode: using $TEST_META_PATH (1 task per program)"
    else
        echo "⚠️ Debug mode: $DEBUG_META not found; using full $TEST_META_PATH"
    fi
fi

# A resume restores max_steps from the run's args.json; passing the default
# here would override it (a 15-step run resumed at 50 steps).
MAX_STEPS_ARGS=()
if [ -n "${MAX_STEPS:-}" ]; then
    MAX_STEPS_ARGS=(--max_steps "$MAX_STEPS")
elif [ "${HAS_RESUME:-0}" -eq 0 ]; then
    MAX_STEPS_ARGS=(--max_steps 50)
fi
PROVIDER_NAME=${PROVIDER_NAME:-"aws"}
REGION=${REGION:-${AWS_REGION:-us-west-2}}
CLIENT_PASSWORD=${CLIENT_PASSWORD:-"osworld-public-evaluation"}
STAGGER_START_SECONDS=${STAGGER_START_SECONDS:-0}
CURRENT_SERVER="${CURRENT_SERVER:-$(hostname)}"
export CURRENT_SERVER

# Provider args for Python
if [ ${#SINGULARITY_HOST_SPECS[@]} -gt 0 ] || [ ${#PROVIDERS_ARGS[@]} -gt 0 ]; then
    _raw_specs=()
    for _hs in "${SINGULARITY_HOST_SPECS[@]}"; do _raw_specs+=("$_hs"); done
    for _pp in "${PROVIDERS_ARGS[@]}"; do
        _prov="${_pp%%:*}"
        [ "$_prov" = "singularity" ] && continue
        _raw_specs+=("$_pp")
    done
    PROVIDER_PYTHON_ARGS=(--providers "${_raw_specs[@]}")
else
    PROVIDER_PYTHON_ARGS=(--provider_name "$PROVIDER_NAME" --num_envs "$NUM_ENVS")
fi

# ===========================================================================
# Model dispatch
# ===========================================================================

cd "$PARENT_DIR"
MODEL_LOWER_DISPATCH=$(echo "$MODEL" | tr '[:upper:]' '[:lower:]')
RUN_GTA_STATUS=0

if [ "$MODEL" == "o3" ]; then
    PLANNER_MODEL="o3"
    _run_python

elif [ "$MODEL_LOWER_DISPATCH" == "qwen" ] || [[ "$MODEL_LOWER_DISPATCH" =~ ^qwen.*(7|8|72|32|27)b ]] || [ "$MODEL_LOWER_DISPATCH" == "qwen35vl" ] || [ "$MODEL_LOWER_DISPATCH" == "qwen35-vl" ] || [ "$MODEL_LOWER_DISPATCH" == "qwen3.5" ] || [[ "$MODEL_LOWER_DISPATCH" == *"qwen"* ]]; then
    # Planner vLLM
    VLLM_PLANNER_BASE_URL=${VLLM_PLANNER_BASE_URL:-"http://localhost:${PLANNER_PORT:-8000}/v1"}
    VLLM_PLANNER_API_KEY=${VLLM_PLANNER_API_KEY:-"EMPTY"}
    _PLANNER_PORT=${PLANNER_PORT:-8000}
    echo "🔌 Using planner vLLM at: $VLLM_PLANNER_BASE_URL (PLANNER_PORT=$_PLANNER_PORT)"
    # Grounding vLLM (set defaults before conditional block)
    _GROUNDING_PORT=${GROUNDING_PORT:-8001}
    GROUNDING_BASE_URL=${GTA1_SERVICE_URL:-"http://localhost:${_GROUNDING_PORT}/v1"}
    export GTA1_SERVICE_URL="$GROUNDING_BASE_URL"
    _resolve_qwen_planner_model

    if [ -n "$REUSE_ACTIONS_FROM" ] && ! _has_py_flag "--reuse_actions_allow_live_fallback"; then
        echo "⏭️  --reuse_actions_from set: strict replay mode, skipping vLLM health checks"
    else
        if [ "${_PRECHECKED_PLANNER_MODEL_READY:-0}" -eq 0 ]; then
            _wait_for_vllm "Planner" "$_PLANNER_PORT" "${VLLM_WAIT_MAX_SEC:-600}" "${VLLM_WAIT_INTERVAL:-10}"
        fi

        # Auto-detect planner model (with mismatch warning)
        if [ "${_PRECHECKED_PLANNER_MODEL_READY:-0}" -eq 1 ]; then
            _DETECTED_PLANNER_MODEL="$_PRECHECKED_PLANNER_MODEL"
        else
            _DETECTED_PLANNER_MODEL="$(_detect_vllm_model "Planner" "$_PLANNER_PORT")"
        fi
        if [ -n "$_DETECTED_PLANNER_MODEL" ]; then
            if [ "$_DETECTED_PLANNER_MODEL" != "$PLANNER_MODEL" ]; then
                if [ "${OSWORLD_BATCH_STRICT_MODEL_MISMATCH:-0}" = "1" ] && [ "${MODEL_EXPLICIT:-0}" = "1" ]; then
                    echo "⏭️  Auto-skip: explicit planner model '$PLANNER_MODEL' does not match served model '$_DETECTED_PLANNER_MODEL'; no evaluation launched."
                    exit 0
                fi
                echo "⚠️  Planner model mismatch: config says '$PLANNER_MODEL', server has '$_DETECTED_PLANNER_MODEL'. Using server value."
            fi
            PLANNER_MODEL="$_DETECTED_PLANNER_MODEL"
        fi

        _wait_for_vllm_chat_completion "Planner" "$_PLANNER_PORT" "$PLANNER_MODEL" "$VLLM_PLANNER_API_KEY" "${VLLM_WAIT_MAX_SEC:-600}" "${VLLM_WAIT_INTERVAL:-10}" "${GTA1_VLLM_PREFLIGHT_CHAT_TIMEOUT:-30}"
        _wait_for_vllm_multimodal_chat_completion "Planner" "$_PLANNER_PORT" "$PLANNER_MODEL" "$VLLM_PLANNER_API_KEY" "${VLLM_WAIT_MAX_SEC:-600}" "${VLLM_WAIT_INTERVAL:-10}" "${GTA1_VLLM_PREFLIGHT_IMAGE_TIMEOUT:-${GTA1_VLLM_PREFLIGHT_CHAT_TIMEOUT:-120}}"

        echo "🔌 Using grounding vLLM at: $GROUNDING_BASE_URL (GROUNDING_PORT=$_GROUNDING_PORT)"
        _wait_for_vllm "Grounding" "$_GROUNDING_PORT" "${GROUNDING_WAIT_MAX_SEC:-300}" "${GROUNDING_WAIT_INTERVAL:-5}"

        # Auto-detect grounding model so _get_combined_model_name picks up the right name
        _DETECTED_GROUNDING_MODEL="$(_detect_vllm_model "Grounding" "$_GROUNDING_PORT")"
        if [ -n "$_DETECTED_GROUNDING_MODEL" ]; then
            export GTA1_MODEL_NAME="$_DETECTED_GROUNDING_MODEL"
        fi
    fi

    _setup_judge_vllm
    _build_stagger_jitter_args

    _run_python \
        --use_vllm_planner \
        --vllm_planner_base_url "$VLLM_PLANNER_BASE_URL" \
        --vllm_planner_api_key "$VLLM_PLANNER_API_KEY" \
        "${JUDGE_ARGS[@]}" \
        "${STAGGER_ARGS[@]}" \
        "${PLANNER_JITTER_ARGS[@]}"

elif [ "$MODEL" == "gemma4" ]; then
    # Gemma 4 31B policy via vLLM
    VLLM_PLANNER_BASE_URL=${VLLM_PLANNER_BASE_URL:-"http://localhost:${PLANNER_PORT:-8000}/v1"}
    VLLM_PLANNER_API_KEY=${VLLM_PLANNER_API_KEY:-"EMPTY"}
    _PLANNER_PORT=${PLANNER_PORT:-8000}
    echo "🔌 Using planner vLLM at: $VLLM_PLANNER_BASE_URL (PLANNER_PORT=$_PLANNER_PORT)"
    # Grounding vLLM
    _GROUNDING_PORT=${GROUNDING_PORT:-8001}
    GROUNDING_BASE_URL=${GTA1_SERVICE_URL:-"http://localhost:${_GROUNDING_PORT}/v1"}
    export GTA1_SERVICE_URL="$GROUNDING_BASE_URL"
    PLANNER_MODEL=${PLANNER_MODEL:-"google/gemma-4-31B-it"}
    if [ -n "$REUSE_ACTIONS_FROM" ] && ! _has_py_flag "--reuse_actions_allow_live_fallback"; then
        echo "⏭️  --reuse_actions_from set: strict replay mode, skipping vLLM health checks"
    else
        _wait_for_vllm "Planner" "$_PLANNER_PORT" "${VLLM_WAIT_MAX_SEC:-600}" "${VLLM_WAIT_INTERVAL:-10}"

        _DETECTED_PLANNER_MODEL="$(_detect_vllm_model "Planner" "$_PLANNER_PORT")"
        if [ -n "$_DETECTED_PLANNER_MODEL" ]; then
            PLANNER_MODEL="$_DETECTED_PLANNER_MODEL"
        fi

        _wait_for_vllm_chat_completion "Planner" "$_PLANNER_PORT" "$PLANNER_MODEL" "$VLLM_PLANNER_API_KEY" "${VLLM_WAIT_MAX_SEC:-600}" "${VLLM_WAIT_INTERVAL:-10}" "${GTA1_VLLM_PREFLIGHT_CHAT_TIMEOUT:-30}"
        _wait_for_vllm_multimodal_chat_completion "Planner" "$_PLANNER_PORT" "$PLANNER_MODEL" "$VLLM_PLANNER_API_KEY" "${VLLM_WAIT_MAX_SEC:-600}" "${VLLM_WAIT_INTERVAL:-10}" "${GTA1_VLLM_PREFLIGHT_IMAGE_TIMEOUT:-${GTA1_VLLM_PREFLIGHT_CHAT_TIMEOUT:-120}}"

        echo "🔌 Using grounding vLLM at: $GROUNDING_BASE_URL (GROUNDING_PORT=$_GROUNDING_PORT)"
        _wait_for_vllm "Grounding" "$_GROUNDING_PORT" "${GROUNDING_WAIT_MAX_SEC:-300}" "${GROUNDING_WAIT_INTERVAL:-5}"

        _DETECTED_GROUNDING_MODEL="$(_detect_vllm_model "Grounding" "$_GROUNDING_PORT")"
        if [ -n "$_DETECTED_GROUNDING_MODEL" ]; then
            export GTA1_MODEL_NAME="$_DETECTED_GROUNDING_MODEL"
        fi
    fi

    _setup_judge_vllm
    _build_stagger_jitter_args

    _run_python \
        --use_vllm_planner \
        --vllm_planner_base_url "$VLLM_PLANNER_BASE_URL" \
        --vllm_planner_api_key "$VLLM_PLANNER_API_KEY" \
        "${JUDGE_ARGS[@]}" \
        "${STAGGER_ARGS[@]}" \
        "${PLANNER_JITTER_ARGS[@]}"

elif [ "$MODEL" == "opencua" ]; then
    VLLM_PLANNER_BASE_URL=${VLLM_PLANNER_BASE_URL:-"http://localhost:${PLANNER_PORT:-8002}/v1"}
    VLLM_PLANNER_API_KEY=${VLLM_PLANNER_API_KEY:-"EMPTY"}
    PLANNER_MODEL="OpenCUA-7B"

    _setup_judge_vllm
    _build_stagger_jitter_args

    _run_python \
        --use_vllm_planner \
        --vllm_planner_base_url "$VLLM_PLANNER_BASE_URL" \
        --vllm_planner_api_key "$VLLM_PLANNER_API_KEY" \
        "${JUDGE_ARGS[@]}" \
        "${STAGGER_ARGS[@]}" \
        "${PLANNER_JITTER_ARGS[@]}"

else
    echo "❌ Error: Unknown model '$MODEL'"
    echo ""
    _usage
    exit 1
fi
RUN_GTA_STATUS=$?

# --- Final cleanup note ---
if [ "${REUSE_PINNED_INSTANCE}" -eq 1 ]; then
    [ "${PROVIDER_NAME:-aws}" = "aws" ] && echo "🧷 Pinned instance reuse enabled: skipping instance termination."
else
    echo "🧹 Instance cleanup is done by run_multienv_gta1.py (only instances from this run)."
fi
exit "$RUN_GTA_STATUS"
