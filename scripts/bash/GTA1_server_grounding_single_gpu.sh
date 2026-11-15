#!/bin/bash
# vLLM server configuration for the grounding model (UI-Venus-1.5-8B)
# Optimized for running on a single GPU (80GB A100 or 141GB H200) alongside the planner server
# This starts the grounding vLLM server on port 8001

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/vllm_launch_utils.sh"
GROUNDING_SERVICE_NAME="grounding"
GROUNDING_PID_FILE=""
GROUNDING_PGID_FILE=""

stop_grounding_from_pid_file() {
    if [ -n "$GROUNDING_PID_FILE" ]; then
        vllm_stop_from_pid_file "$GROUNDING_SERVICE_NAME" "$GROUNDING_PID_FILE" "$GROUNDING_PGID_FILE" "${1:-stop}"
    fi
}

# Cleanup function to ensure vLLM process is killed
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

export LD_LIBRARY_PATH="$CONDA_PREFIX/lib:$LD_LIBRARY_PATH"
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"

# Get the directory where this script is located and parent directory
PARENT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Grounding model (override with GROUNDING_MODEL) and service URL
GROUNDING_MODEL="${GROUNDING_MODEL:-inclusionAI/UI-Venus-1.5-8B}"
vllm_configure_hf_home "$GROUNDING_MODEL" "grounding" || exit 1
GROUNDING_PORT=8001
GROUNDING_PID_FILE="/tmp/osworld_vllm_${GROUNDING_SERVICE_NAME}_${GROUNDING_PORT}.pid"
GROUNDING_PGID_FILE="${GROUNDING_PID_FILE%.pid}.pgid"
vllm_acquire_gpu_startup_locks "$GROUNDING_SERVICE_NAME" "${CUDA_VISIBLE_DEVICES:-0}" || exit 1
vllm_prepare_port_for_launch "$GROUNDING_SERVICE_NAME" "$GROUNDING_PORT" "$GROUNDING_PID_FILE" "$GROUNDING_PGID_FILE" || exit 1

# Parse command-line argument for GPU memory utilization (default: 0.35)
GPU_MEMORY_UTILIZATION="${1:-0.35}"

# Export environment variables for agent to use
export GTA1_MODEL_NAME="${GROUNDING_MODEL}"
export GTA1_SERVICE_URL="http://localhost:${GROUNDING_PORT}/v1"

echo "🚀 Starting Grounding vLLM server (Single GPU Mode)..."
echo "📦 Model: $GROUNDING_MODEL"
echo "🗂️  HF Home: $HF_HOME (HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-0})"
echo "🔌 Port: $GROUNDING_PORT"
echo "💾 GPU Memory: $(awk "BEGIN {printf \"%.0f%%\", $GPU_MEMORY_UTILIZATION * 100}") (optimized for sharing with planner server)"
echo ""

# Start vLLM server for grounding (single GPU optimized)
GROUNDING_LOG_FILE="/tmp/osworld_vllm_grounding_${GROUNDING_PORT}.log"
echo "Grounding vLLM log: $GROUNDING_LOG_FILE"
: > "$GROUNDING_LOG_FILE"

setsid vllm serve ${GROUNDING_MODEL} \
    --host 0.0.0.0 \
    --port ${GROUNDING_PORT} \
    --trust-remote-code \
    --served-model-name ${GROUNDING_MODEL} \
    --tensor-parallel-size 1 \
    --gpu-memory-utilization ${GPU_MEMORY_UTILIZATION} \
    --max-num-seqs 100 \
    --max-model-len 8192 \
    --dtype auto \
    --kv-cache-dtype auto >> "$GROUNDING_LOG_FILE" 2>&1 &

GROUNDING_VLLM_PID=$!
GROUNDING_VLLM_PGID="$(vllm_get_pgid "$GROUNDING_VLLM_PID")"
echo "$GROUNDING_VLLM_PID" > "$GROUNDING_PID_FILE"
if [ -n "$GROUNDING_VLLM_PGID" ]; then
    echo "$GROUNDING_VLLM_PGID" > "$GROUNDING_PGID_FILE"
fi
echo "Grounding vLLM started (pid=$GROUNDING_VLLM_PID, pgid=${GROUNDING_VLLM_PGID:-unknown}, pid_file=$GROUNDING_PID_FILE, log=$GROUNDING_LOG_FILE)"

tail -f "$GROUNDING_LOG_FILE" &
_TAIL_PID=$!

vllm_wait_for_startup_then_release_gpu_locks "$GROUNDING_VLLM_PID" "$GROUNDING_PORT" "$GROUNDING_SERVICE_NAME"

wait "$GROUNDING_VLLM_PID"
EXIT_CODE=$?
kill "$_TAIL_PID" 2>/dev/null; wait "$_TAIL_PID" 2>/dev/null || true
stop_grounding_from_pid_file "exit"
exit "$EXIT_CODE"

# Single GPU Optimization notes:
# --gpu-memory-utilization: Configurable via first argument (default: 0.35 = 35% of GPU)
#   Example: ./GTA1_server_grounding_single_gpu.sh 0.40  (uses 40% GPU memory)
#   For H200 GPUs (141GB), you may be able to use higher values (e.g., 0.40-0.50)
# --max-num-seqs 100: Grounding requests are shorter, can handle more
# --max-model-len 8192: UI-Venus-1.5-8B screenshots exceed 3000 tokens
# Total GPU usage: Adjust based on planner server's GPU memory utilization
