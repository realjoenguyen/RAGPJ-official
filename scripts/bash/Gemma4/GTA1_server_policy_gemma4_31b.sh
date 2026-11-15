#!/bin/bash

# arguments (optional, any order):
#   --gpu_ids 0,1,2,3     Comma-separated GPU device IDs (default: 0,1,2,3)
#   --gpu_frac 0.95       GPU memory utilization 0..1 (default: 0.95)
#   --batch_size 20       vLLM max-num-seqs (default: 20)
#   --port 8000            Policy vLLM port (default: 8000)
#   --max_len 12000        vLLM max-model-len override (default: 12000)
#   --max_bl 40000         vLLM max-num-batched-tokens (prefill budget) (default: 40000)
#   --fa4                  Request Flash Attention 4 env override when supported by installed vLLM
#
# Example: ./GTA1_server_policy_gemma4_31b.sh --gpu_ids 0,1,2,3 --gpu_frac 0.95 --batch_size 20 --max_bl 40000 --max_len 12000
# Example: ./GTA1_server_policy_gemma4_31b.sh --gpu_ids 0,1,2,3 --auto --fa4

# vLLM server configuration for GTA1 Policy Model (Gemma 4 31B)
# Uses google/gemma-4-31B-it (dense 31B, vision+text, GQA 32 heads / 16 KV heads).
# This starts the policy vLLM server on port 8000

# Save the original launch command for later display in monitor/run banner.
_OSWORLD_LAUNCH_CMD="$0 $*"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/../vllm_launch_utils.sh"

# Service identity (used for safe PID-file based cleanup)
POLICY_SERVICE_NAME="policy"
PLANNER_PORT=8000
POLICY_PID_FILE="/tmp/osworld_vllm_${POLICY_SERVICE_NAME}_${PLANNER_PORT}.pid"
POLICY_PGID_FILE="${POLICY_PID_FILE%.pid}.pgid"

set_policy_pid_file() {
    POLICY_PID_FILE="/tmp/osworld_vllm_${POLICY_SERVICE_NAME}_${PLANNER_PORT}.pid"
    POLICY_PGID_FILE="${POLICY_PID_FILE%.pid}.pgid"
}

stop_policy_from_pid_file() {
    vllm_stop_from_pid_file "$POLICY_SERVICE_NAME" "$POLICY_PID_FILE" "$POLICY_PGID_FILE" "${1:-stop}"
}

port_in_use() {
    vllm_port_in_use "$PLANNER_PORT"
}

# Cleanup function to ensure only this script's vLLM process is killed
cleanup() {
    echo ""
    echo "Received shutdown signal. Stopping policy vLLM process..."
    if [ -n "${_TAIL_PID:-}" ]; then
        kill "$_TAIL_PID" 2>/dev/null; wait "$_TAIL_PID" 2>/dev/null || true
    fi
    stop_policy_from_pid_file "signal"
    exit 0
}

# Trap signals for graceful cleanup
trap cleanup SIGINT SIGTERM

# Load CUDA 12.9 toolkit for DeepGEMM runtime JIT compilation
if command -v module >/dev/null 2>&1; then
    module load cuda/12.9 >/dev/null 2>&1 || echo "Warning: failed to 'module load cuda/12.9' — DeepGEMM JIT may fail"
fi

export LD_LIBRARY_PATH="$CONDA_PREFIX/lib:$LD_LIBRARY_PATH"
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-0}"
# Pin torch.compile / CUDA-graph cache to local SSD (default ~/.cache/vllm is on NFS).
# Per-host cache: first launch compiles, subsequent launches hit cache.
export VLLM_CACHE_ROOT="${VLLM_CACHE_ROOT:-/tmp/vllm_cache_${USER}}"

# Defaults
GPU_IDS="0,1,2,3"
GPU_MEMORY_UTILIZATION="0.95"
MAX_NUM_SEQS="20"
PLANNER_PORT_ARG=""
MAX_MODEL_LEN_ARG=""
MAX_BATCH_TOKENS_ARG=""
AUTO_TUNE=false
USE_FA4=false

# Default max_len and max_bl
MAX_MODEL_LEN_DEFAULT="12000"
MAX_BATCH_TOKENS_DEFAULT="40000"

# Parse optional named arguments (any order)
while [[ $# -gt 0 ]]; do
    case "$1" in
        --gpu_ids)
            GPU_IDS="${2:?Error: --gpu_ids requires a value (e.g. 0 or 0,1,2,3)}"
            shift 2
            ;;
        --gpu_frac)
            GPU_MEMORY_UTILIZATION="${2:?Error: --gpu_frac requires a value (e.g. 0.95)}"
            shift 2
            ;;
        --batch_size)
            MAX_NUM_SEQS="${2:?Error: --batch_size requires a value (e.g. 20)}"
            shift 2
            ;;
        --port)
            PLANNER_PORT_ARG="${2:?Error: --port requires a value (e.g. 8000)}"
            shift 2
            ;;
        --max_len)
            MAX_MODEL_LEN_ARG="${2:?Error: --max_len requires a value (e.g. 12000)}"
            shift 2
            ;;
        --max_bl)
            MAX_BATCH_TOKENS_ARG="${2:?Error: --max_bl requires a value (e.g. 40000)}"
            shift 2
            ;;
        --auto)
            AUTO_TUNE=true
            shift
            ;;
        --fa4)
            USE_FA4=true
            shift
            ;;
        -h|--help)
            echo "Usage: $0 [OPTIONS]"
            echo "  --gpu_ids IDS     Comma-separated GPU IDs (default: 0,1,2,3)"
            echo "  --gpu_frac FRAC   GPU memory utilization 0..1 (default: 0.95)"
            echo "  --batch_size N    vLLM max-num-seqs (default: 20)"
            echo "  --port PORT       Policy port (default: 8000)"
            echo "  --max_len N       vLLM max-model-len override (default: 12000)"
            echo "  --max_bl N        vLLM max-num-batched-tokens (default: 40000)"
            echo "  --auto            Auto-tune batch_size/max_bl from GPU free memory"
            echo "  --fa4             Enable Flash Attention 4 (sets VLLM_ATTENTION_BACKEND=FLASH_ATTN)"
            echo "Example: $0 --gpu_ids 0,1,2,3 --auto"
            echo "Example: $0 --gpu_ids 0,1,2,3 --gpu_frac 0.95 --batch_size 20 --max_bl 40000 --max_len 12000"
            exit 0
            ;;
        *)
            echo "Error: Unknown option '$1'. Use --help for usage."
            exit 1
            ;;
    esac
done

# Validate GPU IDs format (comma-separated integers)
if ! [[ "$GPU_IDS" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
    echo "Error: GPU IDs must be comma-separated integers (got: $GPU_IDS)"
    echo "Use --help for usage."
    exit 1
fi

# Validate GPU memory utilization (float between 0 and 1)
if ! [[ "$GPU_MEMORY_UTILIZATION" =~ ^0(\.[0-9]+)?$|^1(\.0+)?$ ]]; then
    echo "Error: GPU_MEMORY_UTILIZATION (--gpu_frac) must be between 0 and 1 (got: $GPU_MEMORY_UTILIZATION)"
    exit 1
fi

# Validate MAX_NUM_SEQS (positive integer)
if ! [[ "$MAX_NUM_SEQS" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: MAX_NUM_SEQS (--batch_size) must be a positive integer (got: $MAX_NUM_SEQS)"
    exit 1
fi

# Validate --max_len when provided (positive integer)
if [ -n "$MAX_MODEL_LEN_ARG" ] && ! [[ "$MAX_MODEL_LEN_ARG" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: --max_len must be a positive integer (got: $MAX_MODEL_LEN_ARG)"
    exit 1
fi

# Validate --max_bl when provided
if [ -n "$MAX_BATCH_TOKENS_ARG" ] && ! [[ "$MAX_BATCH_TOKENS_ARG" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: --max_bl must be a positive integer (got: $MAX_BATCH_TOKENS_ARG)"
    exit 1
fi

# Count number of GPUs for tensor parallelism
TENSOR_PARALLEL_SIZE=$(echo "$GPU_IDS" | tr ',' '\n' | wc -l)

# Validate tensor parallel size compatibility with model architecture
# Gemma 4 31B has 16 KV heads; tensor parallel size must divide 16
MODEL_KV_HEADS=16
if [ $((MODEL_KV_HEADS % TENSOR_PARALLEL_SIZE)) -ne 0 ]; then
    echo "Error: Tensor parallel size ($TENSOR_PARALLEL_SIZE) is incompatible with model architecture"
    echo "   The model has $MODEL_KV_HEADS KV heads, which must be divisible by tensor parallel size"
    echo "   Valid tensor parallel sizes: 1, 2, 4, 8, 16"
    exit 1
fi

# Get the directory where this script is located and parent directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PARENT_DIR="$(cd "$SCRIPT_DIR/../../.." && pwd)"

# Persistent NFS directory for vLLM configs and logs (accessible from any host)
_VLLM_CONFIG_DIR="${PARENT_DIR}/.vllm_server_configs"
mkdir -p "$_VLLM_CONFIG_DIR"

# Load other config from .env file
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a
    source "$SCRIPT_DIR/.env"
    set +a
elif [ -f "$PARENT_DIR/.env" ]; then
    set -a
    source "$PARENT_DIR/.env"
    set +a
fi

# Model
PLANNER_MODEL="google/gemma-4-31B-it"
vllm_configure_hf_home "$PLANNER_MODEL" "policy" || exit 1

# --auto: probe GPU memory and calculate optimal batch/max_bl
if [ "$AUTO_TUNE" = true ]; then
    _MAX_LEN_FOR_AUTO="${MAX_MODEL_LEN_ARG:-$MAX_MODEL_LEN_DEFAULT}"
    echo "Auto-tuning vLLM parameters for $PLANNER_MODEL on GPUs $GPU_IDS..."
    _AUTO_OUTPUT=$(python3 "$PARENT_DIR/GTA1_scripts/auto_tune_vllm.py" \
        --gpu_ids "$GPU_IDS" \
        --model "$PLANNER_MODEL" \
        --gpu_frac "$GPU_MEMORY_UTILIZATION" \
        --max_len "$_MAX_LEN_FOR_AUTO")
    _AUTO_EXIT=$?
    if [ $_AUTO_EXIT -ne 0 ]; then
        echo "Auto-tune failed. Use manual params or check GPU availability."
        exit 1
    fi
    # Parse auto-tuned values (format: KEY=VALUE lines, comments start with #)
    eval "$_AUTO_OUTPUT"
    # Apply: auto values fill in anything the user didn't explicitly set
    [ -z "$MAX_BATCH_TOKENS_ARG" ] && MAX_BATCH_TOKENS_ARG="$MAX_BATCH_TOKENS"
    MAX_NUM_SEQS="$MAX_NUM_SEQS"
    echo "Auto-tune: batch=$MAX_NUM_SEQS max_bl=$MAX_BATCH_TOKENS_ARG"
fi

# Max model length: --max_len overrides env/default
VLLM_MAX_MODEL_LEN_GTA1=${VLLM_MAX_MODEL_LEN_GTA1:-$MAX_MODEL_LEN_DEFAULT}
[ -n "$MAX_MODEL_LEN_ARG" ] && VLLM_MAX_MODEL_LEN_GTA1="$MAX_MODEL_LEN_ARG"

# MM processor cache (GiB)
VLLM_MM_PROCESSOR_CACHE_GB=${VLLM_MM_PROCESSOR_CACHE_GB:-}

# KV cache per GPU (GiB -> bytes)
VLLM_KV_CACHE_MEMORY_GB=${VLLM_KV_CACHE_MEMORY_GB:-}
VLLM_KV_CACHE_MEMORY_BYTES=${VLLM_KV_CACHE_MEMORY_BYTES:-}

# Max batched tokens (prefill budget)
VLLM_MAX_NUM_BATCHED_TOKENS=${VLLM_MAX_NUM_BATCHED_TOKENS:-$MAX_BATCH_TOKENS_DEFAULT}
[ -n "$MAX_BATCH_TOKENS_ARG" ] && VLLM_MAX_NUM_BATCHED_TOKENS="$MAX_BATCH_TOKENS_ARG"
if [ -n "$PLANNER_PORT_ARG" ]; then
    PLANNER_PORT=$PLANNER_PORT_ARG
else
    PLANNER_PORT=${PLANNER_PORT:-8000}
fi
set_policy_pid_file

echo "Starting Policy vLLM server (Gemma 4 31B)..."
echo "Model: $PLANNER_MODEL"
echo "GPU IDs: $GPU_IDS"
echo "Tensor Parallel Size: $TENSOR_PARALLEL_SIZE"
echo "GPU Memory Utilization: $GPU_MEMORY_UTILIZATION"
echo "Max Num Seqs: $MAX_NUM_SEQS"
echo "Max Model Len: $VLLM_MAX_MODEL_LEN_GTA1"
echo "HF Home: $HF_HOME (HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-0})"
echo "Port: $PLANNER_PORT"
if [ "$USE_FA4" = true ]; then
    if vllm_export_env_if_supported VLLM_ATTENTION_BACKEND FLASH_ATTN; then
        echo "Flash Attention 4: ENABLED (VLLM_ATTENTION_BACKEND=FLASH_ATTN)"
    else
        echo "Flash Attention 4: requested, but installed vLLM does not support VLLM_ATTENTION_BACKEND"
    fi
else
    vllm_unset_unsupported_env VLLM_ATTENTION_BACKEND || true
fi
vllm_unset_unsupported_env VLLM_FLASH_ATTN_VERSION || true
echo ""

# Build vLLM extra args (MM cache, KV cache, max-num-batched-tokens)
VLLM_EXTRA_ARGS=()
if [ -n "$VLLM_MM_PROCESSOR_CACHE_GB" ]; then
    VLLM_EXTRA_ARGS+=(--mm-processor-cache-gb "$VLLM_MM_PROCESSOR_CACHE_GB")
    echo "📦 MM processor cache: ${VLLM_MM_PROCESSOR_CACHE_GB} GiB"
fi
if [ -n "$VLLM_KV_CACHE_MEMORY_BYTES" ]; then
    VLLM_EXTRA_ARGS+=(--kv-cache-memory-bytes "$VLLM_KV_CACHE_MEMORY_BYTES")
    echo "KV cache memory: ${VLLM_KV_CACHE_MEMORY_BYTES} bytes (per GPU)"
elif [ -n "$VLLM_KV_CACHE_MEMORY_GB" ]; then
    _bytes=$(python3 -c "print(int(float(${VLLM_KV_CACHE_MEMORY_GB}) * 1024 * 1024 * 1024))")
    VLLM_EXTRA_ARGS+=(--kv-cache-memory-bytes "$_bytes")
    echo "KV cache memory: ${VLLM_KV_CACHE_MEMORY_GB} GiB (per GPU)"
fi
if [ -n "$VLLM_MAX_NUM_BATCHED_TOKENS" ]; then
    VLLM_EXTRA_ARGS+=(--max-num-batched-tokens "$VLLM_MAX_NUM_BATCHED_TOKENS")
    echo "Max num batched tokens: $VLLM_MAX_NUM_BATCHED_TOKENS"
fi

# Start vLLM server for policy on specified GPUs
vllm_acquire_gpu_startup_locks "$POLICY_SERVICE_NAME" "$GPU_IDS" || exit 1
vllm_prepare_port_for_launch "$POLICY_SERVICE_NAME" "$PLANNER_PORT" "$POLICY_PID_FILE" "$POLICY_PGID_FILE" || exit 1

POLICY_LOG_FILE="${_VLLM_CONFIG_DIR}/$(hostname -s)_${PLANNER_PORT}.log"
vllm_rotate_log_before_truncate "$POLICY_LOG_FILE"
: > "$POLICY_LOG_FILE"

CUDA_VISIBLE_DEVICES=${GPU_IDS} setsid vllm serve ${PLANNER_MODEL} \
    --host 0.0.0.0 \
    --port ${PLANNER_PORT} \
    --trust-remote-code \
    --served-model-name ${PLANNER_MODEL} \
    --tensor-parallel-size ${TENSOR_PARALLEL_SIZE} \
    --gpu-memory-utilization ${GPU_MEMORY_UTILIZATION} \
    --enable-prefix-caching \
    --load-format fastsafetensors \
    --max-num-seqs ${MAX_NUM_SEQS} \
    --max-model-len ${VLLM_MAX_MODEL_LEN_GTA1} \
    --dtype auto \
    --kv-cache-dtype auto \
    "${VLLM_EXTRA_ARGS[@]}" >> "$POLICY_LOG_FILE" 2>&1 &

POLICY_VLLM_PID=$!
POLICY_VLLM_PGID="$(vllm_get_pgid "$POLICY_VLLM_PID")"
POLICY_VLLM_PGID_JSON="${POLICY_VLLM_PGID:-null}"
echo "$POLICY_VLLM_PID" > "$POLICY_PID_FILE"
if [ -n "$POLICY_VLLM_PGID" ]; then
    echo "$POLICY_VLLM_PGID" > "$POLICY_PGID_FILE"
fi
echo "$_OSWORLD_LAUNCH_CMD" > "${POLICY_PID_FILE%.pid}.args"
echo "Policy vLLM started (pid=$POLICY_VLLM_PID, pgid=${POLICY_VLLM_PGID:-unknown}, pid_file=$POLICY_PID_FILE, log=$POLICY_LOG_FILE)"

# Save full resolved vLLM config to persistent NFS location for run_multienv_gta1.py
_HOSTNAME="$(hostname -s)"
_CONFIG_FILE="${_VLLM_CONFIG_DIR}/${_HOSTNAME}_${PLANNER_PORT}.json"
cat > "$_CONFIG_FILE" <<VLLM_CFG_EOF
{
    "service": "policy",
    "model": "${PLANNER_MODEL}",
    "port": ${PLANNER_PORT},
    "gpu_ids": "${GPU_IDS}",
    "tensor_parallel_size": ${TENSOR_PARALLEL_SIZE},
    "gpu_memory_utilization": ${GPU_MEMORY_UTILIZATION},
    "max_num_seqs": ${MAX_NUM_SEQS},
    "max_model_len": ${VLLM_MAX_MODEL_LEN_GTA1},
    "dtype": "auto",
    "kv_cache_dtype": "auto",
    "enable_prefix_caching": true,
    "extra_args": "${VLLM_EXTRA_ARGS[*]}",
    "launch_cmd": "${_OSWORLD_LAUNCH_CMD}",
    "hostname": "${_HOSTNAME}",
    "pid": ${POLICY_VLLM_PID},
    "pgid": ${POLICY_VLLM_PGID_JSON},
    "pid_file": "${POLICY_PID_FILE}",
    "pgid_file": "${POLICY_PGID_FILE}",
    "log_file": "${POLICY_LOG_FILE}",
    "started_at": "$(date -Iseconds)"
}
VLLM_CFG_EOF
echo "vLLM config saved to: $_CONFIG_FILE"

# Stream log to terminal so operator can watch startup
tail -f "$POLICY_LOG_FILE" &
_TAIL_PID=$!

vllm_wait_for_startup_then_release_gpu_locks "$POLICY_VLLM_PID" "$PLANNER_PORT" "$POLICY_SERVICE_NAME"

wait "$POLICY_VLLM_PID"
EXIT_CODE=$?
kill "$_TAIL_PID" 2>/dev/null; wait "$_TAIL_PID" 2>/dev/null || true
stop_policy_from_pid_file "exit"

if [ "$EXIT_CODE" -eq 137 ] || [ "$EXIT_CODE" -eq 9 ]; then
    echo "Policy vLLM exited via SIGKILL (likely OOM/resource kill)."
fi

exit "$EXIT_CODE"
