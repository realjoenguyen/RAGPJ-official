#!/bin/bash
# vLLM server configuration for GTA1 Grounding Model (KV-Ground-8B default)
# This starts the grounding vLLM server on port 8001
#
# arguments (optional, any order):
#   --gpu_ids 0,1        Comma-separated GPU device IDs (default: 0)
#   --gpu_frac 0.95      GPU memory utilization 0..1 (default: 0.95)
#   --batch_size 120     vLLM max-num-seqs (default: 120)
#   --max_bl 40000       vLLM max-num-batched-tokens (prefill budget)
#   --model NAME         Model shortname: UI-Venus-8B (default), KV-Ground-8B, MAI-UI-8B
#   --fa4 [true|false]   Force FlashAttention 4 via vLLM attention_config (default: false)
#
# Example: ./GTA1_server_grounding.sh --gpu_ids 0 --gpu_frac 0.95 --batch_size 120 --max_bl 40000
# Example: ./GTA1_server_grounding.sh --model UI-Venus-8B --gpu_ids 0
#
# Save the original launch command for later display in monitor/run banner.
_OSWORLD_LAUNCH_CMD="$0 $*"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/vllm_launch_utils.sh"
vllm_import_auto_restart_env

GROUNDING_CONDA_ENV="${GROUNDING_CONDA_ENV:-osworld}"

activate_grounding_conda_env() {
    local conda_base=""

    if [ -f "$HOME/anaconda3/etc/profile.d/conda.sh" ]; then
        source "$HOME/anaconda3/etc/profile.d/conda.sh"
    elif [ -f "$HOME/miniconda3/etc/profile.d/conda.sh" ]; then
        source "$HOME/miniconda3/etc/profile.d/conda.sh"
    elif command -v conda >/dev/null 2>&1; then
        conda_base="$(conda info --base 2>/dev/null || true)"
        if [ -n "$conda_base" ] && [ -f "$conda_base/etc/profile.d/conda.sh" ]; then
            source "$conda_base/etc/profile.d/conda.sh"
        else
            eval "$(conda shell.bash hook)" || return 1
        fi
    else
        echo "Error: conda is not available; cannot activate ${GROUNDING_CONDA_ENV}."
        return 1
    fi

    conda activate "$GROUNDING_CONDA_ENV"
}

activate_grounding_conda_env || exit 1

# Service identity (used for safe PID-file based cleanup)
# Port is overridable so two jobs on one node can each run a local grounding
# server; PID/PGID file names are re-derived after arg parsing below.
GROUNDING_PORT="${GROUNDING_PORT:-8001}"
GROUNDING_SERVICE_NAME="grounding"
_set_grounding_pid_files() {
    GROUNDING_PID_FILE="/tmp/osworld_vllm_${GROUNDING_SERVICE_NAME}_${GROUNDING_PORT}.pid"
    GROUNDING_PGID_FILE="${GROUNDING_PID_FILE%.pid}.pgid"
}
_set_grounding_pid_files

stop_grounding_from_pid_file() {
    vllm_stop_from_pid_file "$GROUNDING_SERVICE_NAME" "$GROUNDING_PID_FILE" "$GROUNDING_PGID_FILE" "${1:-stop}"
}

port_in_use() {
    vllm_port_in_use "$GROUNDING_PORT"
}

# Cleanup function to ensure only this script's server process is killed
cleanup() {
    echo ""
    echo "Received shutdown signal. Stopping grounding vLLM process..."
    if [ -n "${_TAIL_PID:-}" ]; then
        kill "$_TAIL_PID" 2>/dev/null; wait "$_TAIL_PID" 2>/dev/null || true
    fi
    stop_grounding_from_pid_file "signal"
    exit 0
}

# Trap signals for graceful cleanup
trap cleanup SIGINT SIGTERM

# Load the CUDA 13.0 toolkit matching torch.version.cuda in vLLM 0.28.
# fastsafetensors dlopens unversioned libcudart.so, so the CUDA module must be
# loaded before starting vLLM.
if command -v module >/dev/null 2>&1; then
    if ! module load cuda/13.0 >/dev/null 2>&1; then
        echo "Error: failed to load cuda/13.0; fastsafetensors requires libcudart.so" >&2
        exit 1
    fi
fi

export LD_LIBRARY_PATH="$CONDA_PREFIX/lib:$LD_LIBRARY_PATH"
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"
# Pin torch.compile / CUDA-graph cache to local SSD (default ~/.cache/vllm is on NFS).
# Per-host cache: first launch compiles, subsequent launches hit cache.
export VLLM_CACHE_ROOT="${VLLM_CACHE_ROOT:-/tmp/vllm_cache_${USER}}"

# Defaults
GPU_IDS="0"
GPU_MEMORY_UTILIZATION="0.95"
GROUNDING_MODEL_SHORT=""
USE_FA4=false

# Throughput tuning (can override via env)
# max-num-seqs is effectively "batch size" (concurrent sequences)
GROUNDING_MAX_NUM_SEQS=${GROUNDING_MAX_NUM_SEQS:-120}
# Prefill budget (tokens per iteration). Lower reduces prefill OOM; higher can improve throughput if memory allows.
GROUNDING_MAX_NUM_BATCHED_TOKENS=${GROUNDING_MAX_NUM_BATCHED_TOKENS:-}
# KV cache size per GPU (GiB). Unset = inferred from gpu_memory_utilization.
GROUNDING_KV_CACHE_GB="${GROUNDING_KV_CACHE_GB:-}"

# Backward-compatible parsing:
# - Positional: ./GTA1_server_grounding.sh [GPU_IDS] [GPU_FRAC]
# - Named:      ./GTA1_server_grounding.sh --gpu_ids 0 --gpu_frac 0.95 --batch_size 120
if [[ $# -gt 0 && "$1" != --* ]]; then
    GPU_IDS="${1:-$GPU_IDS}"
    GPU_MEMORY_UTILIZATION="${2:-$GPU_MEMORY_UTILIZATION}"
    shift $(( $# >= 2 ? 2 : $# ))
fi

# Parse optional named args (any order)
while [[ $# -gt 0 ]]; do
    case "$1" in
        --gpu_ids)
            GPU_IDS="${2:?Error: --gpu_ids requires a value (e.g. 0 or 0,1)}"
            shift 2
            ;;
        --gpu_frac)
            GPU_MEMORY_UTILIZATION="${2:?Error: --gpu_frac requires a value (e.g. 0.95)}"
            shift 2
            ;;
        --batch_size)
            GROUNDING_MAX_NUM_SEQS="${2:?Error: --batch_size requires a value (e.g. 120)}"
            shift 2
            ;;
        --max_bl)
            GROUNDING_MAX_NUM_BATCHED_TOKENS="${2:?Error: --max_bl requires a value (e.g. 40000)}"
            shift 2
            ;;
        --model)
            GROUNDING_MODEL_SHORT="${2:?Error: --model requires a value (KV-Ground-8B, UI-Venus-8B, MAI-UI-8B)}"
            shift 2
            ;;
        --port)
            GROUNDING_PORT="${2:?Error: --port requires a value (e.g. 8001)}"
            shift 2
            ;;
        --fa4)
            # Optional value: --fa4 / --fa4 true / --fa4 false
            if [[ "${2:-}" =~ ^([Tt]rue|TRUE|1)$ ]]; then
                USE_FA4=true; shift 2
            elif [[ "${2:-}" =~ ^([Ff]alse|FALSE|0)$ ]]; then
                USE_FA4=false; shift 2
            else
                USE_FA4=true; shift
            fi
            ;;
        -h|--help)
            echo "Usage: $0 [GPU_IDS] [GPU_FRAC] [OPTIONS]"
            echo "  Positional:"
            echo "    GPU_IDS   Comma-separated GPU IDs (default: 0)"
            echo "    GPU_FRAC  GPU memory utilization 0..1 (default: 0.95)"
            echo "  Options:"
            echo "    --gpu_ids IDS     Comma-separated GPU IDs (default: 0)"
            echo "    --gpu_frac FRAC   GPU memory utilization 0..1 (default: 0.95)"
            echo "    --batch_size N    vLLM max-num-seqs (default: 120)"
            echo "    --max_bl N        vLLM max-num-batched-tokens (default: 40000)"
            echo "    --model NAME      Model shortname: UI-Venus-8B (default), KV-Ground-8B, MAI-UI-8B"
            echo "    --port PORT       Grounding port (default: 8001)"
            echo "    --fa4 [true|false] Force FlashAttention 4 via vLLM attention_config (default: false)"
            echo "Examples:"
            echo "  $0 0 0.95"
            echo "  $0 --gpu_ids 0 --gpu_frac 0.95 --batch_size 160 --max_bl 60000"
            exit 0
            ;;
        *)
            echo "❌ Error: Unknown option '$1'. Use --help for usage."
            exit 1
            ;;
    esac
done

# Port may have changed via --port; re-derive the PID/PGID file names from it.
if ! [[ "$GROUNDING_PORT" =~ ^[1-9][0-9]*$ ]] || [ "$GROUNDING_PORT" -gt 65535 ]; then
    echo "❌ Error: --port must be a port number 1-65535 (got: $GROUNDING_PORT)"
    exit 1
fi
_set_grounding_pid_files

# Validate GPU IDs format (comma-separated integers or single integer)
if ! [[ "$GPU_IDS" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
    echo "❌ Error: GPU IDs must be comma-separated integers (got: $GPU_IDS)"
    echo "Use --help for usage."
    exit 1
fi

# Validate GPU memory utilization (must be between 0 and 1)
if ! awk "BEGIN {exit !($GPU_MEMORY_UTILIZATION >= 0 && $GPU_MEMORY_UTILIZATION <= 1)}"; then
    echo "❌ Error: GPU memory utilization must be between 0.0 and 1.0 (got: $GPU_MEMORY_UTILIZATION)"
    exit 1
fi

# Validate batch_size / max_bl / env KV cap
if ! [[ "$GROUNDING_MAX_NUM_SEQS" =~ ^[1-9][0-9]*$ ]]; then
    echo "❌ Error: --batch_size must be a positive integer (got: $GROUNDING_MAX_NUM_SEQS)"
    exit 1
fi
if [ -n "$GROUNDING_MAX_NUM_BATCHED_TOKENS" ] && ! [[ "$GROUNDING_MAX_NUM_BATCHED_TOKENS" =~ ^[1-9][0-9]*$ ]]; then
    echo "❌ Error: --max_bl must be a positive integer (got: $GROUNDING_MAX_NUM_BATCHED_TOKENS)"
    exit 1
fi
if [ -n "$GROUNDING_KV_CACHE_GB" ] && ! [[ "$GROUNDING_KV_CACHE_GB" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    echo "❌ Error: GROUNDING_KV_CACHE_GB must be a positive number (GiB per GPU) (got: $GROUNDING_KV_CACHE_GB)"
    exit 1
fi

# Count number of GPUs for tensor parallelism
TENSOR_PARALLEL_SIZE=$(echo "$GPU_IDS" | tr ',' '\n' | wc -l)

# Get the directory where this script is located and parent directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PARENT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Persistent NFS directory for vLLM configs and logs (accessible from any host)
_VLLM_CONFIG_DIR="${PARENT_DIR}/.vllm_server_configs"
mkdir -p "$_VLLM_CONFIG_DIR"

# Resolve model shortname to full HF model ID
case "${GROUNDING_MODEL_SHORT:-UI-Venus-8B}" in
    KV-Ground-8B)  GROUNDING_MODEL="vocaela/KV-Ground-8B-BaseGuiOwl1.5-0315" ;;
    UI-Venus-8B)   GROUNDING_MODEL="inclusionAI/UI-Venus-1.5-8B" ;;
    MAI-UI-8B)     GROUNDING_MODEL="Tongyi-MAI/MAI-UI-8B" ;;
    *)
        echo "❌ Error: Unknown model '${GROUNDING_MODEL_SHORT}'. Choose from: KV-Ground-8B, UI-Venus-8B, MAI-UI-8B"
        exit 1
        ;;
esac

vllm_configure_hf_home "$GROUNDING_MODEL" "grounding" || exit 1

# Export environment variables for agent to use
export GTA1_MODEL_NAME="${GROUNDING_MODEL}"
export GTA1_SERVICE_URL="http://localhost:${GROUNDING_PORT}/v1"

echo "🚀 Starting Grounding vLLM server..."
echo "📦 Model: $GROUNDING_MODEL"
echo "🎮 GPU IDs: $GPU_IDS"
echo "🔧 Tensor Parallel Size: $TENSOR_PARALLEL_SIZE"
echo "💾 GPU Memory: $(awk "BEGIN {printf \"%.0f%%\", $GPU_MEMORY_UTILIZATION * 100}")"
echo "📊 Max Num Seqs (batch_size): $GROUNDING_MAX_NUM_SEQS"
echo "📦 Max num batched tokens (max_bl): $GROUNDING_MAX_NUM_BATCHED_TOKENS"
if [ "$USE_FA4" = true ]; then
  echo "⚡ FA4: forced via --attention-config (Blackwell/SM100+ recommended; H200/Hopper serving should use FA3)"
else
  echo "⚡ FA4: disabled (vLLM auto-selects the FlashAttention version)"
fi
if [ -n "$GROUNDING_KV_CACHE_GB" ]; then
  echo "📦 KV cache size: ${GROUNDING_KV_CACHE_GB} GiB per GPU"
else
  echo "📦 KV cache size: inferred from --gpu_frac for KV cache"
fi
echo "🗂️  HF Home: $HF_HOME (HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-0})"
echo "🔌 Port: $GROUNDING_PORT"
echo ""

OSWORLD_VLLM_AUTO_RESTART_ATTEMPT="${OSWORLD_VLLM_AUTO_RESTART_ATTEMPT:-0}"
OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS="${OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS:-5}"

EXTRA_ARGS=()
if [ -n "$GROUNDING_KV_CACHE_GB" ]; then
  export GROUNDING_KV_CACHE_GB
  KV_BYTES=$(python - <<'PY'
import os
gb = os.environ.get("GROUNDING_KV_CACHE_GB")
try:
    val = float(gb)
    print(int(val * 1024 * 1024 * 1024))
except Exception:
    print("")
PY
)
  if [ -n "$KV_BYTES" ]; then
    EXTRA_ARGS+=(--kv-cache-memory-bytes "$KV_BYTES")
  fi
fi

ATTENTION_CONFIG_FOR_CONFIG="null"
if [ "$USE_FA4" = true ]; then
  ATTENTION_CONFIG_FOR_CONFIG='{"backend":"FLASH_ATTN","flash_attn_version":4}'
  EXTRA_ARGS+=(--attention-config "$ATTENTION_CONFIG_FOR_CONFIG")
fi
EXTRA_ARGS_DISPLAY="${EXTRA_ARGS[*]}"
EXTRA_ARGS_JSON_ESCAPED="${EXTRA_ARGS_DISPLAY//\\/\\\\}"
EXTRA_ARGS_JSON_ESCAPED="${EXTRA_ARGS_JSON_ESCAPED//\"/\\\"}"

# Start vLLM server for grounding on specified GPUs
vllm_acquire_gpu_startup_locks "$GROUNDING_SERVICE_NAME" "$GPU_IDS" || exit 1
vllm_prepare_port_for_launch "$GROUNDING_SERVICE_NAME" "$GROUNDING_PORT" "$GROUNDING_PID_FILE" "$GROUNDING_PGID_FILE" || exit 1

GROUNDING_LOG_FILE="${_VLLM_CONFIG_DIR}/$(hostname -s)_${GROUNDING_PORT}.log"
if [ "${OSWORLD_VLLM_AUTO_RESTART_APPEND_LOG:-0}" = "1" ] && [ -f "$GROUNDING_LOG_FILE" ]; then
    {
        echo ""
        echo "===== grounding vLLM auto-restart attempt ${OSWORLD_VLLM_AUTO_RESTART_ATTEMPT} at $(date -Iseconds) ====="
    } >> "$GROUNDING_LOG_FILE"
else
    vllm_rotate_log_before_truncate "$GROUNDING_LOG_FILE"
    : > "$GROUNDING_LOG_FILE"
fi
VLLM_LAUNCH_LOG_OFFSET="$(wc -c <"$GROUNDING_LOG_FILE" 2>/dev/null || echo 0)"

CUDA_VISIBLE_DEVICES=${GPU_IDS} setsid vllm serve ${GROUNDING_MODEL} \
    --host 0.0.0.0 \
    --port ${GROUNDING_PORT} \
    --trust-remote-code \
    --served-model-name ${GROUNDING_MODEL} \
    --tensor-parallel-size ${TENSOR_PARALLEL_SIZE} \
    --gpu-memory-utilization ${GPU_MEMORY_UTILIZATION} \
    --enable-prefix-caching \
    --load-format fastsafetensors \
    --enable-chunked-prefill \
    --max-num-seqs ${GROUNDING_MAX_NUM_SEQS} \
    ${GROUNDING_MAX_NUM_BATCHED_TOKENS:+--max-num-batched-tokens ${GROUNDING_MAX_NUM_BATCHED_TOKENS}} \
    --max-model-len 8192 \
    --dtype auto \
    --kv-cache-dtype auto \
    "${EXTRA_ARGS[@]}" >> "$GROUNDING_LOG_FILE" 2>&1 &

GROUNDING_VLLM_PID=$!
GROUNDING_VLLM_PGID="$(vllm_get_pgid "$GROUNDING_VLLM_PID")"
GROUNDING_VLLM_PGID_JSON="${GROUNDING_VLLM_PGID:-null}"
echo "$GROUNDING_VLLM_PID" > "$GROUNDING_PID_FILE"
if [ -n "$GROUNDING_VLLM_PGID" ]; then
    echo "$GROUNDING_VLLM_PGID" > "$GROUNDING_PGID_FILE"
fi
echo "$_OSWORLD_LAUNCH_CMD" > "${GROUNDING_PID_FILE%.pid}.args"
echo "Grounding vLLM started (pid=$GROUNDING_VLLM_PID, pgid=${GROUNDING_VLLM_PGID:-unknown}, pid_file=$GROUNDING_PID_FILE, log=$GROUNDING_LOG_FILE)"

# Save full resolved vLLM config to persistent NFS location for run_multienv_gta1.py
_HOSTNAME="$(hostname -s)"
_CONFIG_FILE="${_VLLM_CONFIG_DIR}/${_HOSTNAME}_${GROUNDING_PORT}.json"
cat > "$_CONFIG_FILE" <<VLLM_CFG_EOF
{
    "service": "grounding",
    "model": "${GROUNDING_MODEL}",
    "port": ${GROUNDING_PORT},
    "gpu_ids": "${GPU_IDS}",
    "tensor_parallel_size": ${TENSOR_PARALLEL_SIZE},
    "gpu_memory_utilization": ${GPU_MEMORY_UTILIZATION},
    "max_num_seqs": ${GROUNDING_MAX_NUM_SEQS},
    "max_model_len": 8192,
    "dtype": "auto",
    "kv_cache_dtype": "auto",
    "load_format": "fastsafetensors",
    "enable_prefix_caching": true,
    "enable_chunked_prefill": true,
    "use_fa4": ${USE_FA4},
    "attention_config": ${ATTENTION_CONFIG_FOR_CONFIG},
    "extra_args": "${EXTRA_ARGS_JSON_ESCAPED}",
    "launch_cmd": "${_OSWORLD_LAUNCH_CMD}",
    "hostname": "${_HOSTNAME}",
    "pid": ${GROUNDING_VLLM_PID},
    "pgid": ${GROUNDING_VLLM_PGID_JSON},
    "pid_file": "${GROUNDING_PID_FILE}",
    "pgid_file": "${GROUNDING_PGID_FILE}",
    "log_file": "${GROUNDING_LOG_FILE}",
    "started_at": "$(date -Iseconds)"
}
VLLM_CFG_EOF
echo "📝 vLLM config saved to: $_CONFIG_FILE"

# Stream log to terminal so operator can watch startup
tail -f "$GROUNDING_LOG_FILE" &
_TAIL_PID=$!

vllm_wait_for_startup_then_release_gpu_locks "$GROUNDING_VLLM_PID" "$GROUNDING_PORT" "$GROUNDING_SERVICE_NAME"

wait "$GROUNDING_VLLM_PID"
EXIT_CODE=$?
kill "$_TAIL_PID" 2>/dev/null; wait "$_TAIL_PID" 2>/dev/null || true

if [ "$EXIT_CODE" -eq 137 ] || [ "$EXIT_CODE" -eq 9 ]; then
    echo "⚠️ Grounding vLLM exited via SIGKILL (likely OOM/resource kill)."
fi

if vllm_should_restart_after_exit "$GROUNDING_LOG_FILE" "$EXIT_CODE" "$VLLM_LAUNCH_LOG_OFFSET"; then
    vllm_print_restart_diagnostics "$GROUNDING_SERVICE_NAME" "$GROUNDING_LOG_FILE" "$EXIT_CODE" "$VLLM_LAUNCH_LOG_OFFSET" "$GROUNDING_VLLM_PID" "$GROUNDING_VLLM_PGID" "$GPU_IDS" | tee -a "$GROUNDING_LOG_FILE" || true
    if [ "$OSWORLD_VLLM_AUTO_RESTART_ATTEMPT" -ge "$OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS" ]; then
        echo "Grounding vLLM auto-restart limit reached (${OSWORLD_VLLM_AUTO_RESTART_ATTEMPT}/${OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS}); not restarting."
    else
        NEXT_RESTART_ATTEMPT=$((OSWORLD_VLLM_AUTO_RESTART_ATTEMPT + 1))
        echo "Grounding vLLM died with EngineDead/OOM symptoms; auto-restarting with lower memory pressure (attempt ${NEXT_RESTART_ATTEMPT}/${OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS})."

        vllm_downscale_int_var GROUNDING_MAX_NUM_SEQS "${OSWORLD_VLLM_AUTO_RESTART_MIN_BATCH_SIZE:-1}" "${OSWORLD_VLLM_AUTO_RESTART_BATCH_PERCENT:-75}" "grounding --batch_size"
        vllm_downscale_int_var GROUNDING_MAX_NUM_BATCHED_TOKENS "${OSWORLD_VLLM_AUTO_RESTART_MIN_MAX_BL:-1024}" "${OSWORLD_VLLM_AUTO_RESTART_MAX_BL_PERCENT:-75}" "grounding --max_bl"
        vllm_downscale_number_var GROUNDING_KV_CACHE_GB "${OSWORLD_VLLM_AUTO_RESTART_MIN_KV_GB:-1}" "${OSWORLD_VLLM_AUTO_RESTART_KV_PERCENT:-80}" "grounding GROUNDING_KV_CACHE_GB"
        vllm_downscale_number_var GPU_MEMORY_UTILIZATION "${OSWORLD_VLLM_AUTO_RESTART_MIN_GPU_FRAC:-0.20}" "${OSWORLD_VLLM_AUTO_RESTART_GPU_FRAC_PERCENT:-90}" "grounding --gpu_frac"

        RESTART_ARGS=(
            --gpu_ids "$GPU_IDS"
            --gpu_frac "$GPU_MEMORY_UTILIZATION"
            --batch_size "$GROUNDING_MAX_NUM_SEQS"
            --model "${GROUNDING_MODEL_SHORT:-KV-Ground-8B}"
        )
        [ -n "$GROUNDING_MAX_NUM_BATCHED_TOKENS" ] && RESTART_ARGS+=(--max_bl "$GROUNDING_MAX_NUM_BATCHED_TOKENS")
        [ "$USE_FA4" = true ] && RESTART_ARGS+=(--fa4 true)

        stop_grounding_from_pid_file "auto-restart"
        [ -n "$GROUNDING_KV_CACHE_GB" ] && export GROUNDING_KV_CACHE_GB
        export OSWORLD_VLLM_AUTO_RESTART_ATTEMPT="$NEXT_RESTART_ATTEMPT"
        export OSWORLD_VLLM_AUTO_RESTART_APPEND_LOG=1
        exec "$0" "${RESTART_ARGS[@]}"
    fi
fi

stop_grounding_from_pid_file "exit"

exit "$EXIT_CODE"

# Optimization notes:
# --tensor-parallel-size: Set to number of GPUs (configurable via GPU_IDS argument)
# --gpu-memory-utilization: Configurable via second argument (default: 0.95)
#   For H200 GPUs (141GB), you may be able to use higher values (e.g., 0.95-0.98)
#   Example: ./GTA1_server_grounding.sh 0 0.90  # Single GPU with 90% memory
#   Example: ./GTA1_server_grounding.sh 0,1 0.85  # Two GPUs with 85% memory
# --max-num-seqs 200: Grounding requests are faster, can handle more concurrent requests
# --max-model-len 4096: Grounding model has shorter context requirements
# --dtype auto: Automatically choose best dtype
# --kv-cache-dtype auto: Automatically choose best KV cache dtype
