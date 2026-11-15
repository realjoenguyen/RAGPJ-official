#!/bin/bash

# arguments (optional, any order):
#   --gpu_ids 0,1,2,3     Comma-separated GPU device IDs (default: 0,1,2,3)
#   --gpu_frac 0.95       GPU memory utilization 0..1 (default: 0.80)
#   --batch_size 20       vLLM max-num-seqs (default: 30)
#   --port 8000            Policy vLLM port (default: 8000)
#   --tutorial             max-model-len 22000
#   --max_bl 20000         vLLM max-num-batched-tokens (prefill budget) (overrides env default)
#
# Example: ./GTA1_server_policy_qwen_72b.sh --gpu_ids 0 --gpu_frac 0.95 --batch_size 20 --tutorial --max_bl 20000

# vLLM server configuration for GTA1 Policy Model (Qwen 72B)
# This starts the policy vLLM server on port 8000

_OSWORLD_LAUNCH_CMD="$0 $*"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/../vllm_launch_utils.sh"

POLICY_SERVICE_NAME="policy"
POLICY_PID_FILE=""
POLICY_PGID_FILE=""

stop_policy_from_pid_file() {
    if [ -n "$POLICY_PID_FILE" ]; then
        vllm_stop_from_pid_file "$POLICY_SERVICE_NAME" "$POLICY_PID_FILE" "$POLICY_PGID_FILE" "${1:-stop}"
    fi
}

# Cleanup function to ensure vLLM process is killed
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

export LD_LIBRARY_PATH="$CONDA_PREFIX/lib:$LD_LIBRARY_PATH"
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"

# Defaults
TUTORIAL_MODE=false
GPU_IDS="0,1,2,3"
GPU_MEMORY_UTILIZATION="0.80"
MAX_NUM_SEQS="30"
PLANNER_PORT_ARG=""
MAX_MODEL_LEN_ARG=""
MAX_BATCH_TOKENS_ARG=""

# Parse optional named arguments (any order)
while [[ $# -gt 0 ]]; do
    case "$1" in
        --tutorial)
            TUTORIAL_MODE=true
            shift
            ;;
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
            MAX_BATCH_TOKENS_ARG="${2:?Error: --max_bl requires a value (e.g. 20000)}"
            shift 2
            ;;
        -h|--help)
            echo "Usage: $0 [OPTIONS]"
            echo "  --gpu_ids IDS     Comma-separated GPU IDs (default: 0,1,2,3)"
            echo "  --gpu_frac FRAC   GPU memory utilization 0..1 (default: 0.80)"
            echo "  --batch_size N    vLLM max-num-seqs (default: 30)"
            echo "  --port PORT       Policy port (default: 8000)"
            echo "  --max_len N       vLLM max-model-len override (sets VLLM_MAX_MODEL_LEN_GTA1)"
            echo "  --tutorial        max-model-len 22000"
            echo "  --max_bl N        vLLM max-num-batched-tokens (prefill budget) (e.g. 20000)"
            echo "Example: $0 --gpu_ids 0 --gpu_frac 0.95 --batch_size 20 --tutorial --max_bl 20000"
            exit 0
            ;;
        *)
            echo "❌ Error: Unknown option '$1'. Use --help for usage."
            exit 1
            ;;
    esac
done

# Validate GPU IDs format (comma-separated integers)
if ! [[ "$GPU_IDS" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
    echo "❌ Error: GPU IDs must be comma-separated integers (got: $GPU_IDS)"
    echo "Use --help for usage."
    exit 1
fi

# Validate GPU memory utilization (float between 0 and 1)
if ! [[ "$GPU_MEMORY_UTILIZATION" =~ ^0(\.[0-9]+)?$|^1(\.0+)?$ ]]; then
    echo "❌ Error: GPU_MEMORY_UTILIZATION (--gpu_frac) must be between 0 and 1 (got: $GPU_MEMORY_UTILIZATION)"
    exit 1
fi

# Validate MAX_NUM_SEQS (positive integer)
if ! [[ "$MAX_NUM_SEQS" =~ ^[1-9][0-9]*$ ]]; then
    echo "❌ Error: MAX_NUM_SEQS (--batch_size) must be a positive integer (got: $MAX_NUM_SEQS)"
    exit 1
fi

# Validate --max_len when provided (positive integer)
if [ -n "$MAX_MODEL_LEN_ARG" ] && ! [[ "$MAX_MODEL_LEN_ARG" =~ ^[1-9][0-9]*$ ]]; then
    echo "❌ Error: --max_len must be a positive integer (got: $MAX_MODEL_LEN_ARG)"
    exit 1
fi

# Validate --max_bl when provided
if [ -n "$MAX_BATCH_TOKENS_ARG" ] && ! [[ "$MAX_BATCH_TOKENS_ARG" =~ ^[1-9][0-9]*$ ]]; then
    echo "❌ Error: --max_bl must be a positive integer (got: $MAX_BATCH_TOKENS_ARG)"
    exit 1
fi

# Count number of GPUs for tensor parallelism
TENSOR_PARALLEL_SIZE=$(echo "$GPU_IDS" | tr ',' '\n' | wc -l)

# Validate tensor parallel size compatibility with model architecture
# Qwen2.5-VL-72B has 64 attention heads, so tensor parallel size must divide 64
# Valid values: 1, 2, 4, 8, 16, 32, 64
MODEL_ATTENTION_HEADS=64
if [ $((MODEL_ATTENTION_HEADS % TENSOR_PARALLEL_SIZE)) -ne 0 ]; then
    echo "❌ Error: Tensor parallel size ($TENSOR_PARALLEL_SIZE) is incompatible with model architecture"
    echo "   The model has $MODEL_ATTENTION_HEADS attention heads, which must be divisible by tensor parallel size"
    echo "   Valid tensor parallel sizes: 1, 2, 4, 8, 16, 32, 64"
    echo ""
    echo "   Suggested GPU configurations:"
    echo "     - 4 GPUs:  $0 --gpu_ids 0,1,2,3"
    echo "     - 8 GPUs:  $0 --gpu_ids 0,1,2,3,4,5,6,7"
    echo "     - 2 GPUs:  $0 --gpu_ids 0,1"
    exit 1
fi

# Get the directory where this script is located and parent directory
PARENT_DIR="$(cd "$SCRIPT_DIR/../../.." && pwd)"

# Persistent NFS directory for vLLM configs and logs (accessible from any host)
_VLLM_CONFIG_DIR="${PARENT_DIR}/.vllm_server_configs"
mkdir -p "$_VLLM_CONFIG_DIR"

# Load other config from .env file (but override PLANNER_MODEL for Qwen)
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a
    source "$SCRIPT_DIR/.env"
    set +a
elif [ -f "$PARENT_DIR/.env" ]; then
    set -a
    source "$PARENT_DIR/.env"
    set +a
fi
PLANNER_MODEL=${PLANNER_MODEL:-$POLICY_MODEL}

# Shared max model length: 32000 with --tutorial, else default 12000 (override via .env when not --tutorial)
if [ "$TUTORIAL_MODE" = true ]; then
    VLLM_MAX_MODEL_LEN_GTA1=22000
else
    VLLM_MAX_MODEL_LEN_GTA1=${VLLM_MAX_MODEL_LEN_GTA1:-12000}
fi
[ -n "$MAX_MODEL_LEN_ARG" ] && VLLM_MAX_MODEL_LEN_GTA1="$MAX_MODEL_LEN_ARG"

# MM (multimodal) processor cache size in GiB (default vLLM: 4).
# Note: Encoder cache (image embeddings) and MM processor cache share GPU memory. Increasing
# this *reduces* the encoder cache (fewer "image items" and lower token budget in the log).
# Use a higher value only if you need more processor cache and accept fewer cached images;
VLLM_MM_PROCESSOR_CACHE_GB=${VLLM_MM_PROCESSOR_CACHE_GB:-}

# KV cache size per GPU (bytes). Unset = vLLM infers from gpu_memory_utilization.
# When set, overrides gpu_memory_utilization for KV cache; use for fine-grained control.
# Example: 20 GiB = 21474836480, or set VLLM_KV_CACHE_MEMORY_GB=20 (script converts to bytes).
# Unset by default: vLLM auto-fills KV to the --gpu_frac budget.
VLLM_KV_CACHE_MEMORY_GB=${VLLM_KV_CACHE_MEMORY_GB:-}
VLLM_KV_CACHE_MEMORY_BYTES=${VLLM_KV_CACHE_MEMORY_BYTES:-}

# MM cache: VLLM_MM_PROCESSOR_CACHE_GB opts in to a cap.

# Max tokens per batch (prefill budget). Unset = vLLM default.
# VLLM_MAX_NUM_BATCHED_TOKENS=${VLLM_MAX_NUM_BATCHED_TOKENS:-250000}
VLLM_MAX_NUM_BATCHED_TOKENS=${VLLM_MAX_NUM_BATCHED_TOKENS:-25000}
[ -n "$MAX_BATCH_TOKENS_ARG" ] && VLLM_MAX_NUM_BATCHED_TOKENS="$MAX_BATCH_TOKENS_ARG"

# Hardcode Qwen 72B policy model and port (qwen=8000, qwen_alt=8004)
# PLANNER_MODEL and PLANNER_PORT from .env; --port overrides
PLANNER_MODEL=${PLANNER_MODEL:-"Qwen/Qwen2.5-VL-72B-Instruct-AWQ"}
vllm_configure_hf_home "$PLANNER_MODEL" "policy" || exit 1
if [ -n "$PLANNER_PORT_ARG" ]; then
    PLANNER_PORT=$PLANNER_PORT_ARG
else
    PLANNER_PORT=${PLANNER_PORT:-8000}
fi
POLICY_PID_FILE="/tmp/osworld_vllm_${POLICY_SERVICE_NAME}_${PLANNER_PORT}.pid"
POLICY_PGID_FILE="${POLICY_PID_FILE%.pid}.pgid"
vllm_acquire_gpu_startup_locks "$POLICY_SERVICE_NAME" "$GPU_IDS" || exit 1
vllm_prepare_port_for_launch "$POLICY_SERVICE_NAME" "$PLANNER_PORT" "$POLICY_PID_FILE" "$POLICY_PGID_FILE" || exit 1

echo "🚀 Starting Policy vLLM server (Qwen 72B)..."
echo "📦 Model: $PLANNER_MODEL"
echo "🎮 GPU IDs: $GPU_IDS"
echo "🔧 Tensor Parallel Size: $TENSOR_PARALLEL_SIZE"
echo "🧠 GPU Memory Utilization: $GPU_MEMORY_UTILIZATION"
echo "📊 Max Num Seqs: $MAX_NUM_SEQS"
echo "📏 Max Model Len: $VLLM_MAX_MODEL_LEN_GTA1${TUTORIAL_MODE:+ (--tutorial)}"
echo "🗂️  HF Home: $HF_HOME (HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-0})"
echo "🔌 Port: $PLANNER_PORT"
echo ""

# Build vLLM args (optional MM cache, KV cache size, max-num-batched-tokens)
VLLM_EXTRA_ARGS=()
if [ -n "$VLLM_MM_PROCESSOR_CACHE_GB" ]; then
    VLLM_EXTRA_ARGS+=(--mm-processor-cache-gb "$VLLM_MM_PROCESSOR_CACHE_GB")
    echo "📦 MM processor cache: ${VLLM_MM_PROCESSOR_CACHE_GB} GiB"
fi
# KV cache size: per-GPU in bytes (when set, overrides gpu_memory_utilization for KV)
if [ -n "$VLLM_KV_CACHE_MEMORY_BYTES" ]; then
    VLLM_EXTRA_ARGS+=(--kv-cache-memory-bytes "$VLLM_KV_CACHE_MEMORY_BYTES")
    echo "📦 KV cache memory: ${VLLM_KV_CACHE_MEMORY_BYTES} bytes (per GPU)"
elif [ -n "$VLLM_KV_CACHE_MEMORY_GB" ]; then
    _bytes=$((${VLLM_KV_CACHE_MEMORY_GB} * 1024 * 1024 * 1024))
    VLLM_EXTRA_ARGS+=(--kv-cache-memory-bytes "$_bytes")
    echo "📦 KV cache memory: ${VLLM_KV_CACHE_MEMORY_GB} GiB (per GPU) = $_bytes bytes"
fi
if [ -n "$VLLM_MAX_NUM_BATCHED_TOKENS" ]; then
    VLLM_EXTRA_ARGS+=(--max-num-batched-tokens "$VLLM_MAX_NUM_BATCHED_TOKENS")
    echo "📦 Max num batched tokens: $VLLM_MAX_NUM_BATCHED_TOKENS"
else
    echo "📦 Max num batched tokens: (vLLM default)"
fi
# Optional: FP8 KV cache uses ~half the memory (e.g. VLLM_KV_CACHE_DTYPE=fp8) so you can increase max-num-seqs
if [ -n "$VLLM_KV_CACHE_DTYPE" ]; then
    VLLM_EXTRA_ARGS+=(--kv-cache-dtype "$VLLM_KV_CACHE_DTYPE")
    echo "📦 KV cache dtype: $VLLM_KV_CACHE_DTYPE"
fi

# print MM cache size
echo "📦 KV cache size: ${VLLM_KV_CACHE_MEMORY_GB} GiB"

# Start vLLM server for policy on specified GPUs
# --scheduling-policy priority: judge/select requests (extra_body priority=0) are scheduled before policy requests
POLICY_LOG_FILE="${_VLLM_CONFIG_DIR}/$(hostname -s)_${PLANNER_PORT}.log"
echo "Policy vLLM log: $POLICY_LOG_FILE"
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
    --max-num-seqs ${MAX_NUM_SEQS} \
    --max-model-len ${VLLM_MAX_MODEL_LEN_GTA1} \
    --scheduling-policy priority \
    --dtype auto \
    --kv-cache-dtype auto \
    --enable-chunked-prefill \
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
_VLLM_CONFIG_DIR="${PARENT_DIR}/.vllm_server_configs"
mkdir -p "$_VLLM_CONFIG_DIR"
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
    "enable_chunked_prefill": true,
    "scheduling_policy": "priority",
    "extra_args": "${VLLM_EXTRA_ARGS[*]}",
    "launch_cmd": "${_OSWORLD_LAUNCH_CMD:-$0 $*}",
    "hostname": "${_HOSTNAME}",
    "pid": ${POLICY_VLLM_PID},
    "pgid": ${POLICY_VLLM_PGID_JSON},
    "pid_file": "${POLICY_PID_FILE}",
    "pgid_file": "${POLICY_PGID_FILE}",
    "log_file": "${POLICY_LOG_FILE}",
    "started_at": "$(date -Iseconds)"
}
VLLM_CFG_EOF
echo "📝 vLLM config saved to: $_CONFIG_FILE"

tail -f "$POLICY_LOG_FILE" &
_TAIL_PID=$!

vllm_wait_for_startup_then_release_gpu_locks "$POLICY_VLLM_PID" "$PLANNER_PORT" "$POLICY_SERVICE_NAME"

wait "$POLICY_VLLM_PID"
EXIT_CODE=$?
kill "$_TAIL_PID" 2>/dev/null; wait "$_TAIL_PID" 2>/dev/null || true
stop_policy_from_pid_file "exit"
exit "$EXIT_CODE"

# Optimization notes for 72B model:
# --tensor-parallel-size: Set to number of GPUs (must divide evenly into 64 attention heads)
#   Valid values: 1, 2, 4, 8, 16, 32, 64 (typically 4 or 8 for 72B model)
# --gpu-memory-utilization 0.85: Reduced from 0.95 to leave room for KV cache (Qwen2.5-VL-72B is very memory-intensive)
# --max-num-seqs 40: Reduced from 80 to prevent OOM with 72B model and KV cache
# --max-model-len 8192: Limit context length to conserve KV cache memory for 72B model
# --enable-prefix-caching: Cache prompt prefixes for faster inference
# --enable-chunked-prefill: Chunk large prefills and interleave with decode for better TTFT and GPU utilization
# --dtype auto: Automatically choose best dtype
# --kv-cache-dtype auto: Automatically choose best KV cache dtype
#
# Reduce KV cache to increase batch size (max-num-seqs or prefill batch):
# 1. Lower max-model-len: VLLM_MAX_MODEL_LEN_GTA1=8192 (or 10000). Less context = less KV per sequence = more concurrent seqs or headroom for prefill.
# 2. Cap KV cache: VLLM_KV_CACHE_MEMORY_GB=16 (or 12). Frees GPU memory for larger max-num-seqs or VLLM_MAX_NUM_BATCHED_TOKENS.
# 3. Quantized KV cache (half the memory): add --kv-cache-dtype fp8 to vLLM (replace auto). Check vLLM/docs for fp8 support on your build.
# 4. Then raise batch: e.g. MAX_NUM_SEQS=40 or 50, or VLLM_MAX_NUM_BATCHED_TOKENS=320000.
#
# max-num-batched-tokens (optional, set via VLLM_MAX_NUM_BATCHED_TOKENS):
# - Lower (e.g. 8192–16384) if you get OOM during prefill with large VL prompts.
# - Higher (e.g. 65536–131072) if you have memory headroom and want better throughput/TTFT.
#
# If you see "Waiting: N reqs" and low generation throughput (vLLM stuck):
# 1. Reduce client concurrency: run with fewer envs, e.g. ./run_gta.sh qwen 72b 2
# 2. Lower max-model-len to save KV cache: VLLM_MAX_MODEL_LEN_GTA1=8192 (or 10000)
# 3. If GPU memory allows, try slightly higher max-num-seqs, e.g. $0 0,1,2,3 0.80 40
# 4. Otherwise lower max-num-seqs (e.g. 16) with fewer num_envs so each request finishes sooner
# 5. If OOM during prefill: set VLLM_MAX_NUM_BATCHED_TOKENS=16384 (or lower)
