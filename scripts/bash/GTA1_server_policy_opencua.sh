#!/bin/bash
# vLLM server configuration for GTA1 Policy Model (OpenCUA-7B)
# This starts the policy vLLM server on port 8002

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/vllm_launch_utils.sh"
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

# Parse GPU IDs argument (default: 0)
# Accept comma-separated GPU IDs like "0,1" or single GPU ID like "0"
GPU_IDS_STR=${1:-0}

# Convert comma-separated string to array
IFS=',' read -ra GPU_IDS <<< "$GPU_IDS_STR"

# Validate each GPU ID (must be non-negative integer)
for gpu_id in "${GPU_IDS[@]}"; do
    if ! [[ "$gpu_id" =~ ^[0-9]+$ ]] || [ "$gpu_id" -lt 0 ]; then
        echo "❌ Error: GPU ID must be a non-negative integer (got: $gpu_id)"
        echo "Usage: $0 [GPU_IDS]"
        echo "  GPU_IDS: Comma-separated GPU device IDs to use (e.g., '0' or '0,1') (default: 0)"
        exit 1
    fi
done

# Count number of GPUs
GPU_COUNT=${#GPU_IDS[@]}

# Create comma-separated string for CUDA_VISIBLE_DEVICES
CUDA_VISIBLE_DEVICES_VAL=$(IFS=','; echo "${GPU_IDS[*]}")

# Get the directory where this script is located and parent directory
PARENT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Persistent NFS directory for vLLM configs and logs (accessible from any host)
_VLLM_CONFIG_DIR="${PARENT_DIR}/.vllm_server_configs"
mkdir -p "$_VLLM_CONFIG_DIR"

# Load other config from .env file (but override PLANNER_MODEL for OpenCUA)
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a
    source "$SCRIPT_DIR/.env"
    set +a
elif [ -f "$PARENT_DIR/.env" ]; then
    set -a
    source "$PARENT_DIR/.env"
    set +a
fi

# Hardcode OpenCUA policy model and port (opencua=8002)
PLANNER_MODEL="xlangai/OpenCUA-7B"
vllm_configure_hf_home "$PLANNER_MODEL" "policy" || exit 1
PLANNER_PORT=8002
POLICY_PID_FILE="/tmp/osworld_vllm_${POLICY_SERVICE_NAME}_${PLANNER_PORT}.pid"
POLICY_PGID_FILE="${POLICY_PID_FILE%.pid}.pgid"
vllm_acquire_gpu_startup_locks "$POLICY_SERVICE_NAME" "$CUDA_VISIBLE_DEVICES_VAL" || exit 1
vllm_prepare_port_for_launch "$POLICY_SERVICE_NAME" "$PLANNER_PORT" "$POLICY_PID_FILE" "$POLICY_PGID_FILE" || exit 1

echo "🚀 Starting Policy vLLM server (OpenCUA-7B)..."
echo "📦 Model: $PLANNER_MODEL"
echo "🗂️  HF Home: $HF_HOME (HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-0})"
echo "🎮 GPU IDs: $CUDA_VISIBLE_DEVICES_VAL (Tensor Parallel Size: $GPU_COUNT)"
echo "🔌 Port: $PLANNER_PORT"
echo ""

# Start vLLM server for policy on specified GPU(s)
# IMPORTANT: OpenCUA-7B requires auto dtype (NOT bfloat16 or fp8)
# Using bfloat16 or fp8 causes severe generation throughput degradation
POLICY_LOG_FILE="${_VLLM_CONFIG_DIR}/$(hostname -s)_${PLANNER_PORT}.log"
echo "Policy vLLM log: $POLICY_LOG_FILE"
vllm_rotate_log_before_truncate "$POLICY_LOG_FILE"
: > "$POLICY_LOG_FILE"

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
    "gpu_ids": "${CUDA_VISIBLE_DEVICES_VAL}",
    "tensor_parallel_size": ${GPU_COUNT},
    "gpu_memory_utilization": 0.95,
    "max_num_seqs": 100,
    "dtype": "auto",
    "kv_cache_dtype": "auto",
    "enable_prefix_caching": true,
    "launch_cmd": "$0 $*",
    "hostname": "${_HOSTNAME}",
    "log_file": "${POLICY_LOG_FILE}",
    "started_at": "$(date -Iseconds)"
}
VLLM_CFG_EOF
echo "📝 vLLM config saved to: $_CONFIG_FILE"

CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES_VAL} setsid vllm serve ${PLANNER_MODEL} \
    --host 0.0.0.0 \
    --port ${PLANNER_PORT} \
    --trust-remote-code \
    --served-model-name OpenCUA-7B \
    --tensor-parallel-size ${GPU_COUNT} \
    --gpu-memory-utilization 0.95 \
    --enable-prefix-caching \
    --max-num-seqs 100 \
    --dtype auto \
    --kv-cache-dtype auto >> "$POLICY_LOG_FILE" 2>&1 &

POLICY_VLLM_PID=$!
POLICY_VLLM_PGID="$(vllm_get_pgid "$POLICY_VLLM_PID")"
echo "$POLICY_VLLM_PID" > "$POLICY_PID_FILE"
if [ -n "$POLICY_VLLM_PGID" ]; then
    echo "$POLICY_VLLM_PGID" > "$POLICY_PGID_FILE"
fi
echo "Policy vLLM started (pid=$POLICY_VLLM_PID, pgid=${POLICY_VLLM_PGID:-unknown}, pid_file=$POLICY_PID_FILE, log=$POLICY_LOG_FILE)"

tail -f "$POLICY_LOG_FILE" &
_TAIL_PID=$!

vllm_wait_for_startup_then_release_gpu_locks "$POLICY_VLLM_PID" "$PLANNER_PORT" "$POLICY_SERVICE_NAME"

wait "$POLICY_VLLM_PID"
EXIT_CODE=$?
kill "$_TAIL_PID" 2>/dev/null; wait "$_TAIL_PID" 2>/dev/null || true
stop_policy_from_pid_file "exit"
exit "$EXIT_CODE"

# Optimization notes:
# CRITICAL: OpenCUA-7B MUST use --dtype auto (NOT bfloat16 or fp8)
#   - Using bfloat16 causes generation throughput to drop from 20+ to 8.7 tokens/s
#   - The model was trained in float32 and requires full precision for proper inference
# --max-num-seqs 100: Higher than Qwen due to better memory efficiency
# --gpu-memory-utilization 0.95: Use most of GPU memory for better throughput
# --enable-prefix-caching: Cache prompt prefixes for faster multi-turn inference
# --dtype auto: Automatically choose best dtype for the model (float32 for OpenCUA-7B)
# --kv-cache-dtype auto: Automatically choose best KV cache dtype
# Port 8002: Different from OpenCUA main server (8000) to avoid conflicts
