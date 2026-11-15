#!/bin/bash

# arguments (optional, any order):
#   --gpu_ids 0           Comma-separated GPU device IDs (default: 0)
#   --gpu_frac 0.95       GPU memory utilization 0..1 (default: 0.95)
#   --batch_size 20       vLLM max-num-seqs (default: 20)
#   --port 8000            Policy vLLM port (default: 8000)
#   --max_len 30000        vLLM max-model-len override (default: 30000)
#   --max_bl 40000         vLLM max-num-batched-tokens (prefill budget) (default: 40000)
#
# Example: ./GTA1_server_policy_qwen38_27b.sh --gpu_ids 0 --gpu_frac 0.62 --batch_size 32 --max_bl 40000 --max_len 30000

# vLLM server configuration for GTA1 Policy Model (Qwen3.8-27B, FP8 by default)
# Uses "Qwen/Qwen3.8-27B-FP8" by default; override with PLANNER_MODEL env var
# (PLANNER_MODEL=Qwen/Qwen3.8-27B selects the BF16 checkpoint: ~54G of weights,
# so it needs 2 GPUs when sharing a node with the grounding server).
# Qwen3.8-27B's config.json is model_type qwen3_5 (same hybrid Gated DeltaNet
# architecture as Qwen3.5-27B), so any vLLM >= 0.17 that serves Qwen3.5 works.
# Thinking is ON by default for this model; the agent disables it per request via
# chat_template_kwargs.enable_thinking=false (configs/hyperparams_decoding_profiles.yaml).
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

# Load CUDA 12.9 toolkit for flashinfer GDN-kernel JIT compilation (Qwen3.5/3.8
# hybrid attention). Without this, CUDA_HOME defaults to /usr/local/apps/cuda
# (bare parent dir, no bin/), the flashinfer JIT runs /usr/local/apps/cuda/bin/nvcc
# which does not exist, ninja exits 127 and the vLLM EngineCore dies on first
# request — every subsequent chat/completions call returns 500.
if command -v module >/dev/null 2>&1; then
    module load cuda/12.9 >/dev/null 2>&1 || echo "Warning: failed to 'module load cuda/12.9' — flashinfer GDN JIT may fail"
fi

export LD_LIBRARY_PATH="$CONDA_PREFIX/lib:$LD_LIBRARY_PATH"
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-0}"

# Defaults: single GPU, FP8 checkpoint. Qwen3.8 keeps only 16 full-attention
# layers (the rest are linear Gated DeltaNet), so KV cache is cheap and a 30k
# context fits beside the grounding server on one 80G GPU.
GPU_IDS="0"
GPU_MEMORY_UTILIZATION="0.95"
MAX_NUM_SEQS="32"
PLANNER_PORT_ARG=""
MAX_MODEL_LEN_ARG=""
MAX_BATCH_TOKENS_ARG=""
AUTO_TUNE=false

# Default max_len and max_bl (overridden by args or .env)
MAX_MODEL_LEN_DEFAULT="30000"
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
        -h|--help)
            echo "Usage: $0 [OPTIONS]"
            echo "  --gpu_ids IDS     Comma-separated GPU IDs (default: 0,1,2,3)"
            echo "  --gpu_frac FRAC   GPU memory utilization 0..1 (default: 0.95)"
            echo "  --batch_size N    vLLM max-num-seqs (default: 20)"
            echo "  --port PORT       Policy port (default: 8000)"
            echo "  --max_len N       vLLM max-model-len override (default: 12000)"
            echo "  --max_bl N        vLLM max-num-batched-tokens (default: 40000)"
            echo "  --auto            Auto-tune batch_size/max_bl from GPU free memory"
            echo "Example: $0 --gpu_ids 0,1,2,3 --auto"
            echo "Example: $0 --gpu_ids 0,1,2,3 --gpu_frac 0.95 --batch_size 20 --max_bl 40000 --max_len 12000"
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
# Qwen3.8-27B: 24 attention heads and 4 KV heads (config.json). Tensor parallel
# size must divide both, so the valid sizes are 1, 2 and 4.
MODEL_ATTENTION_HEADS=24
MODEL_KV_HEADS=4
if [ $((MODEL_ATTENTION_HEADS % TENSOR_PARALLEL_SIZE)) -ne 0 ] || [ $((MODEL_KV_HEADS % TENSOR_PARALLEL_SIZE)) -ne 0 ]; then
    echo "❌ Error: Tensor parallel size ($TENSOR_PARALLEL_SIZE) is incompatible with model architecture"
    echo "   The model has $MODEL_ATTENTION_HEADS attention heads and $MODEL_KV_HEADS KV heads; both must be divisible by tensor parallel size"
    echo "   Valid tensor parallel sizes for Qwen3.8-27B: 1, 2, 4"
    exit 1
fi

# Get the directory where this script is located and parent directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PARENT_DIR="$(cd "$SCRIPT_DIR/../../.." && pwd)"

# Persistent NFS directory for vLLM configs and logs (accessible from any host)
_VLLM_CONFIG_DIR="${PARENT_DIR}/.vllm_server_configs"
mkdir -p "$_VLLM_CONFIG_DIR"

# Persist torch.compile + CUDA graph artifacts across restarts (huge startup win).
export VLLM_CACHE_ROOT="${VLLM_CACHE_ROOT:-${PARENT_DIR}/.vllm_cache}"
mkdir -p "$VLLM_CACHE_ROOT"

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

# Model: official Qwen3.8-27B FP8 checkpoint. Override with PLANNER_MODEL for
# the BF16 repo (Qwen/Qwen3.8-27B) or a local path.
PLANNER_MODEL="${PLANNER_MODEL:-Qwen/Qwen3.8-27B-FP8}"
vllm_configure_hf_home "$PLANNER_MODEL" "policy" || exit 1

# --auto: probe GPU memory and calculate optimal batch/max_bl
if [ "$AUTO_TUNE" = true ]; then
    _MAX_LEN_FOR_AUTO="${MAX_MODEL_LEN_ARG:-$MAX_MODEL_LEN_DEFAULT}"
    echo "🔍 Auto-tuning vLLM parameters for $PLANNER_MODEL on GPUs $GPU_IDS..."
    _AUTO_OUTPUT=$(python3 "$PARENT_DIR/GTA1_scripts/auto_tune_vllm.py" \
        --gpu_ids "$GPU_IDS" \
        --model "$PLANNER_MODEL" \
        --gpu_frac "$GPU_MEMORY_UTILIZATION" \
        --max_len "$_MAX_LEN_FOR_AUTO")
    _AUTO_EXIT=$?
    if [ $_AUTO_EXIT -ne 0 ]; then
        echo "❌ Auto-tune failed. Use manual params or check GPU availability."
        exit 1
    fi
    # Parse auto-tuned values (format: KEY=VALUE lines, comments start with #)
    eval "$_AUTO_OUTPUT"
    # Apply: auto values fill in anything the user didn't explicitly set
    [ -z "$MAX_BATCH_TOKENS_ARG" ] && MAX_BATCH_TOKENS_ARG="$MAX_BATCH_TOKENS"
    MAX_NUM_SEQS="$MAX_NUM_SEQS"
    echo "✅ Auto-tune: batch=$MAX_NUM_SEQS max_bl=$MAX_BATCH_TOKENS_ARG"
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

echo "🚀 Starting Policy vLLM server (Qwen3.8-27B)..."
echo "📦 Model: $PLANNER_MODEL"
echo "🎮 GPU IDs: $GPU_IDS"
echo "🔧 Tensor Parallel Size: $TENSOR_PARALLEL_SIZE"
echo "🧠 GPU Memory Utilization: $GPU_MEMORY_UTILIZATION"
echo "📊 Max Num Seqs: $MAX_NUM_SEQS"
echo "📏 Max Model Len: $VLLM_MAX_MODEL_LEN_GTA1"
echo "🗂️  HF Home: $HF_HOME (HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-0})"
echo "🔌 Port: $PLANNER_PORT"
echo ""

# Build vLLM extra args (MM cache, KV cache, max-num-batched-tokens)
VLLM_EXTRA_ARGS=()
if [ -n "$VLLM_MM_PROCESSOR_CACHE_GB" ]; then
    VLLM_EXTRA_ARGS+=(--mm-processor-cache-gb "$VLLM_MM_PROCESSOR_CACHE_GB")
    echo "📦 MM processor cache: ${VLLM_MM_PROCESSOR_CACHE_GB} GiB"
fi
if [ -n "$VLLM_KV_CACHE_MEMORY_BYTES" ]; then
    VLLM_EXTRA_ARGS+=(--kv-cache-memory-bytes "$VLLM_KV_CACHE_MEMORY_BYTES")
    echo "📦 KV cache memory: ${VLLM_KV_CACHE_MEMORY_BYTES} bytes (per GPU)"
elif [ -n "$VLLM_KV_CACHE_MEMORY_GB" ]; then
    _bytes=$(python3 -c "print(int(float(${VLLM_KV_CACHE_MEMORY_GB}) * 1024 * 1024 * 1024))")
    VLLM_EXTRA_ARGS+=(--kv-cache-memory-bytes "$_bytes")
    echo "📦 KV cache memory: ${VLLM_KV_CACHE_MEMORY_GB} GiB (per GPU)"
fi
if [ -n "$VLLM_MAX_NUM_BATCHED_TOKENS" ]; then
    VLLM_EXTRA_ARGS+=(--max-num-batched-tokens "$VLLM_MAX_NUM_BATCHED_TOKENS")
    echo "📦 Max num batched tokens: $VLLM_MAX_NUM_BATCHED_TOKENS"
fi

# --reasoning-parser qwen3 is a safety net: if a request ever arrives without
# chat_template_kwargs.enable_thinking=false, the <think> block is routed to
# reasoning_content instead of polluting the parsed action text.
VLLM_OPTIONAL_ARGS=(--load-format fastsafetensors --reasoning-parser qwen3)
USE_MAMBA_CACHE_MODE=false
USE_DEFAULT_CHAT_TEMPLATE_KWARGS=false
if command -v vllm >/dev/null 2>&1; then
    _VLLM_SERVE_HELP="$(vllm serve --help 2>&1 || true)"
    if grep -q -- '--mamba-cache-mode' <<< "$_VLLM_SERVE_HELP"; then
        VLLM_OPTIONAL_ARGS+=(--mamba-cache-mode all)
        USE_MAMBA_CACHE_MODE=true
    fi
    unset _VLLM_SERVE_HELP
fi
# Thinking is ON by default for Qwen3.8. Make the *server* default
# enable_thinking=false so every client path (agent, run_gta.sh readiness
# probes, ad-hoc curl) gets instruct mode even without chat_template_kwargs;
# per-request chat_template_kwargs still override it. Added unconditionally:
# newer vLLM's `vllm serve --help` is abbreviated and does not list every flag,
# so probing the help text (as done for --mamba-cache-mode above) silently
# skipped it. The flag exists in every vLLM that can serve Qwen3.5/3.8; an
# unsupported build fails fast with "unrecognized arguments" in the server log.
if [ "${OSWORLD_QWEN38_DEFAULT_THINKING_OFF:-1}" = "1" ]; then
    VLLM_OPTIONAL_ARGS+=(--default-chat-template-kwargs '{"enable_thinking": false}')
    USE_DEFAULT_CHAT_TEMPLATE_KWARGS=true
fi
if [ "$USE_MAMBA_CACHE_MODE" = false ]; then
    echo "ℹ️ Skipping --mamba-cache-mode all; this vLLM build does not support it."
fi

# FlashInfer GDN JIT cache pre-flight (Qwen3.5/3.8 hybrid attention).
# After torch.compile, vLLM does a first-prefill warmup that triggers FlashInfer's
# GDN kernel JIT compile (nvcc + ninja, 2-5 min cold). Once gdn_prefill_sm*.so
# exists in ~/.cache/flashinfer/<ver>/<arch>/cached_ops/, restarts skip JIT.
# Cache is NFS-shared across hosts.
_FI_VER=$(python3 -c "import flashinfer; print(flashinfer.__version__)" 2>/dev/null)
if [ -n "$_FI_VER" ]; then
    _FI_SO=$(compgen -G "${HOME}/.cache/flashinfer/${_FI_VER}/*/cached_ops/gdn_prefill_sm*/gdn_prefill_sm*.so" 2>/dev/null | head -1)
    if [ -n "$_FI_SO" ]; then
        echo "✅ FlashInfer GDN cache hot (v$_FI_VER): $(basename "$_FI_SO")"
    else
        echo "⚠️ FlashInfer GDN cache cold (flashinfer=$_FI_VER) — first prefill will JIT (~3-5 min, nvcc+ninja)"
        echo "   This is NOT a freeze; watch progress with: pgrep -af 'ninja|nvcc' | head"
        echo "   Cache will land at: ~/.cache/flashinfer/${_FI_VER}/<sm_arch>/cached_ops/gdn_prefill_sm*/ (NFS-shared)"
    fi
fi

vllm_acquire_gpu_startup_locks "$POLICY_SERVICE_NAME" "$GPU_IDS" || exit 1
vllm_prepare_port_for_launch "$POLICY_SERVICE_NAME" "$PLANNER_PORT" "$POLICY_PID_FILE" "$POLICY_PGID_FILE" || exit 1

# Start vLLM server for policy on specified GPUs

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
    --enable-chunked-prefill \
    "${VLLM_OPTIONAL_ARGS[@]}" \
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
    "enable_chunked_prefill": true,
    "load_format": "fastsafetensors",
    "use_mamba_cache_mode": ${USE_MAMBA_CACHE_MODE},
    "default_enable_thinking_false": ${USE_DEFAULT_CHAT_TEMPLATE_KWARGS},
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
echo "📝 vLLM config saved to: $_CONFIG_FILE"

# Stream log to terminal so operator can watch startup
tail -f "$POLICY_LOG_FILE" &
_TAIL_PID=$!

vllm_wait_for_startup_then_release_gpu_locks "$POLICY_VLLM_PID" "$PLANNER_PORT" "$POLICY_SERVICE_NAME"

wait "$POLICY_VLLM_PID"
EXIT_CODE=$?
kill "$_TAIL_PID" 2>/dev/null; wait "$_TAIL_PID" 2>/dev/null || true
stop_policy_from_pid_file "exit"

if [ "$EXIT_CODE" -eq 137 ] || [ "$EXIT_CODE" -eq 9 ]; then
    echo "⚠️ Policy vLLM exited via SIGKILL (likely OOM/resource kill)."
fi

exit "$EXIT_CODE"
