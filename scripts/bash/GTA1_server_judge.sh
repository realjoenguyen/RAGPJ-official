#!/bin/bash
# vLLM server for GTA1 Judge (selection) LLM — same model as planner by default
# This starts the judge vLLM server on port 8003
# Use this with --judge_seperate_vllm when running run_gta.sh (qwen/opencua)
#
# Model: JUDGE_MODEL if set, otherwise POLICY_MODEL/PLANNER_MODEL from .env (same as policy)
# Usage: ./GTA1_server_judge.sh [GPU_IDS] [GPU_MEMORY_UTILIZATION] [MAX_NUM_SEQS]
#   Example: ./GTA1_server_judge.sh 4,5,6,7 0.80 30   # 4 GPUs, same config as planner

# Cleanup function to ensure vLLM process is killed
cleanup() {
    echo ""
    echo "Received shutdown signal. Force killing judge vLLM processes..."
    pkill -9 -f "vllm serve.*8003"
    exit 0
}

# Trap signals for graceful cleanup
trap cleanup SIGINT SIGTERM

export LD_LIBRARY_PATH="$CONDA_PREFIX/lib:$LD_LIBRARY_PATH"
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"

# Parse GPU IDs argument (default: same as planner layout, e.g. 0,1,2,3 for 4 GPUs)
# Use different GPUs than planner if running planner and judge on same machine
GPU_IDS=${1:-0,1,2,3}
GPU_MEMORY_UTILIZATION=${2:-0.80}
MAX_NUM_SEQS=${3:-30}

# Validate GPU IDs format (comma-separated integers)
if ! [[ "$GPU_IDS" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
    echo "❌ Error: GPU IDs must be comma-separated integers (got: $GPU_IDS)"
    echo "Usage: $0 [GPU_IDS] [GPU_MEMORY_UTILIZATION] [MAX_NUM_SEQS]"
    echo "  GPU_IDS: Comma-separated GPU device IDs (default: 0,1,2,3)"
    echo "  GPU_MEMORY_UTILIZATION: vLLM GPU memory utilization fraction (default: 0.80)"
    echo "  MAX_NUM_SEQS: vLLM max concurrent sequences (default: 30)"
    echo "  Example: $0 4,5,6,7 0.80 30   # 4 GPUs (e.g. when planner uses 0,1,2,3)"
    exit 1
fi

# Validate GPU memory utilization (float between 0 and 1)
if ! [[ "$GPU_MEMORY_UTILIZATION" =~ ^0(\.[0-9]+)?$|^1(\.0+)?$ ]]; then
    echo "❌ Error: GPU_MEMORY_UTILIZATION must be a number between 0 and 1 (got: $GPU_MEMORY_UTILIZATION)"
    exit 1
fi

if ! [[ "$MAX_NUM_SEQS" =~ ^[1-9][0-9]*$ ]]; then
    echo "❌ Error: MAX_NUM_SEQS must be a positive integer (got: $MAX_NUM_SEQS)"
    exit 1
fi

# Count number of GPUs for tensor parallelism
TENSOR_PARALLEL_SIZE=$(echo "$GPU_IDS" | tr ',' '\n' | wc -l)

# Get the directory where this script is located and parent directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/vllm_launch_utils.sh"
PARENT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Persistent NFS directory for vLLM configs and logs (accessible from any host)
_VLLM_CONFIG_DIR="${PARENT_DIR}/.vllm_server_configs"
mkdir -p "$_VLLM_CONFIG_DIR"

# Load config from .env — use JUDGE_MODEL if set, else POLICY_MODEL or PLANNER_MODEL (same as policy)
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

# Judge model: same as policy by default
JUDGE_MODEL=${JUDGE_MODEL:-${PLANNER_MODEL}}
if [ -z "$JUDGE_MODEL" ]; then
    echo "❌ Error: Set JUDGE_MODEL or POLICY_MODEL (or PLANNER_MODEL) in .env (e.g. Qwen/Qwen2.5-VL-72B-Instruct-AWQ or OpenCUA-7B)"
    exit 1
fi
vllm_configure_hf_home "$JUDGE_MODEL" "judge" || exit 1

JUDGE_PORT=8003
VLLM_MAX_MODEL_LEN_GTA1=${VLLM_MAX_MODEL_LEN_GTA1:-30000}
VLLM_MM_PROCESSOR_CACHE_GB=${VLLM_MM_PROCESSOR_CACHE_GB:-}

echo "🚀 Starting Judge vLLM server (same model as policy by default)..."
echo "📦 Model: $JUDGE_MODEL"
echo "🎮 GPU IDs: $GPU_IDS"
echo "🔧 Tensor Parallel Size: $TENSOR_PARALLEL_SIZE"
echo "🧠 GPU Memory Utilization: $GPU_MEMORY_UTILIZATION"
echo "📊 Max Num Seqs: $MAX_NUM_SEQS"
echo "📏 Max Model Len: $VLLM_MAX_MODEL_LEN_GTA1"
echo "🗂️  HF Home: $HF_HOME (HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-0})"
echo "🔌 Port: $JUDGE_PORT"
echo ""

VLLM_EXTRA_ARGS=()
if [ -n "$VLLM_MM_PROCESSOR_CACHE_GB" ]; then
    VLLM_EXTRA_ARGS+=(--mm-processor-cache-gb "$VLLM_MM_PROCESSOR_CACHE_GB")
    echo "📦 MM processor cache: ${VLLM_MM_PROCESSOR_CACHE_GB} GiB"
fi

vllm_prepare_port_for_launch "judge" "$JUDGE_PORT" "" "" || exit 1

# Save full resolved vLLM config to persistent NFS location for run_multienv_gta1.py
_VLLM_CONFIG_DIR="${PARENT_DIR}/.vllm_server_configs"
mkdir -p "$_VLLM_CONFIG_DIR"
_HOSTNAME="$(hostname -s)"
_CONFIG_FILE="${_VLLM_CONFIG_DIR}/${_HOSTNAME}_${JUDGE_PORT}.json"
cat > "$_CONFIG_FILE" <<VLLM_CFG_EOF
{
    "service": "judge",
    "model": "${JUDGE_MODEL}",
    "port": ${JUDGE_PORT},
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
    "log_file": "${_VLLM_CONFIG_DIR}/${_HOSTNAME}_${JUDGE_PORT}.log",
    "launch_cmd": "$0 $*",
    "hostname": "${_HOSTNAME}",
    "started_at": "$(date -Iseconds)"
}
VLLM_CFG_EOF
JUDGE_LOG_FILE="${_VLLM_CONFIG_DIR}/${_HOSTNAME}_${JUDGE_PORT}.log"
echo "📝 vLLM config saved to: $_CONFIG_FILE"
echo "📄 Judge vLLM log: $JUDGE_LOG_FILE"

vllm_acquire_gpu_startup_locks "judge" "$GPU_IDS" || exit 1
vllm_rotate_log_before_truncate "$JUDGE_LOG_FILE"
CUDA_VISIBLE_DEVICES=${GPU_IDS} vllm serve ${JUDGE_MODEL} \
    --host 0.0.0.0 \
    --port ${JUDGE_PORT} \
    --trust-remote-code \
    --served-model-name ${JUDGE_MODEL} \
    --tensor-parallel-size ${TENSOR_PARALLEL_SIZE} \
    --gpu-memory-utilization ${GPU_MEMORY_UTILIZATION} \
    --enable-prefix-caching \
    --max-num-seqs ${MAX_NUM_SEQS} \
    --max-model-len ${VLLM_MAX_MODEL_LEN_GTA1} \
    --scheduling-policy priority \
    --dtype auto \
    --kv-cache-dtype auto \
    --enable-chunked-prefill \
    "${VLLM_EXTRA_ARGS[@]}" 2>&1 | tee "$JUDGE_LOG_FILE" &

JUDGE_PIPE_PID=$!
vllm_wait_for_startup_then_release_gpu_locks "$JUDGE_PIPE_PID" "$JUDGE_PORT" "judge"
wait "$JUDGE_PIPE_PID"
