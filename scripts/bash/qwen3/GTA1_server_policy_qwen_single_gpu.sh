#!/bin/bash
# vLLM server configuration for GTA1 Policy Model (Qwen)
# Optimized for running on a single 80GB GPU alongside the grounding server
# This starts the policy vLLM server on port 8000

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

# Get the directory where this script is located and parent directory
PARENT_DIR="$(cd "$SCRIPT_DIR/../../.." && pwd)"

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

# Hardcode Qwen policy model and port (qwen=8000)
# PLANNER_MODEL="Qwen/Qwen2.5-VL-7B-Instruct"
PLANNER_MODEL="Qwen/Qwen3-VL-8B-Thinking"
vllm_configure_hf_home "$PLANNER_MODEL" "policy" || exit 1
PLANNER_PORT=8000
POLICY_PID_FILE="/tmp/osworld_vllm_${POLICY_SERVICE_NAME}_${PLANNER_PORT}.pid"
POLICY_PGID_FILE="${POLICY_PID_FILE%.pid}.pgid"
vllm_acquire_gpu_startup_locks "$POLICY_SERVICE_NAME" "${CUDA_VISIBLE_DEVICES:-0}" || exit 1
vllm_prepare_port_for_launch "$POLICY_SERVICE_NAME" "$PLANNER_PORT" "$POLICY_PID_FILE" "$POLICY_PGID_FILE" || exit 1

echo "🚀 Starting Policy vLLM server (Single GPU Mode)..."
echo "📦 Model: $PLANNER_MODEL"
echo "🗂️  HF Home: $HF_HOME (HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-0})"
echo "🔌 Port: $PLANNER_PORT"
echo "💾 GPU Memory: 35% (optimized for sharing with grounding server)"
echo ""

# Start vLLM server for policy (single GPU optimized)
POLICY_LOG_FILE="/tmp/osworld_vllm_policy_${PLANNER_PORT}.log"
echo "Policy vLLM log: $POLICY_LOG_FILE"
: > "$POLICY_LOG_FILE"

setsid vllm serve ${PLANNER_MODEL} \
    --host 0.0.0.0 \
    --port ${PLANNER_PORT} \
    --trust-remote-code \
    --served-model-name ${PLANNER_MODEL} \
    --limit-mm-per-prompt "$(vllm_qwen3_vl_dummy_profile_json)" \
    --tensor-parallel-size 1 \
    --gpu-memory-utilization 0.35 \
    --enable-chunked-prefill \
    --max-num-seqs 40 \
    --max-model-len 15000 \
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

# Single GPU Optimization notes:
# --gpu-memory-utilization 0.35: Uses 35% of GPU (28GB on 80GB GPU) - Qwen2.5-VL needs more KV cache headroom
# --max-num-seqs 40: Reduced to prevent OOM when both models run simultaneously
# --max-model-len 6144: Limit context length to conserve KV cache memory
# This leaves 65% GPU memory for the grounding server and KV cache headroom
