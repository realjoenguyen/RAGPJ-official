#!/bin/bash

# arguments (optional, any order):
#   --gpu_ids 0,1,2,3     Comma-separated GPU device IDs (default: 0,1,2,3)
#   --gpu_frac 0.95       GPU memory utilization 0..1 (default: 0.95)
#   --batch_size 20       vLLM max-num-seqs (default: 20)
#   --port 8000            Policy vLLM port (default: 8000)
#   --max_len 12000        vLLM max-model-len override (default: 12000)
#   --max_bl 40000         vLLM max-num-batched-tokens (prefill budget) (default: 40000)
#   --kv-cache-dtype DTYPE vLLM KV cache dtype (default: auto; e.g. fp8)
#   --lmcache             Enable LMCache in-process KV offload/reuse
#   --lmcache-mp          Enable LMCache shared MP connector (requires lmcache server)
#   --fast_start           Faster compiled startup: cap CUDA graph capture at 32
#   --max_cudagraph 32     Cap CUDA graph capture size
#   --cudagraph_sizes CSV  Explicit CUDA graph capture sizes, e.g. 1,2,4,8,16,32
#   --cache_root PATH      vLLM compile/cache root (default: /tmp/vllm_cache_$USER)
#   --dtype DTYPE          vLLM compute dtype (default: auto; fp8 KV auto-promotes to bfloat16)
#
# Example: ./GTA1_server_policy_qwen_32b_awq.sh --gpu_ids 0,1,2,3 --gpu_frac 0.95 --batch_size 20 --max_bl 40000 --max_len 12000

# vLLM server configuration for GTA1 Policy Model (Qwen3-VL-32B-Instruct-AWQ)
# Uses QuantTrio/Qwen3-VL-32B-Instruct-AWQ (dense 32B AWQ).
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
    if [ -n "${_MM_CACHE_WATCHDOG_PID:-}" ]; then
        kill "$_MM_CACHE_WATCHDOG_PID" 2>/dev/null; wait "$_MM_CACHE_WATCHDOG_PID" 2>/dev/null || true
    fi
    stop_policy_from_pid_file "signal"
    exit 0
}

# Trap signals for graceful cleanup
trap cleanup SIGINT SIGTERM

# Load CUDA 12.9 toolkit for runtime/JIT kernels used by newer vLLM backends.
if command -v module >/dev/null 2>&1; then
    module load cuda/12.9 >/dev/null 2>&1 || echo "Warning: failed to 'module load cuda/12.9' — vLLM JIT kernels may fail"
fi

export LD_LIBRARY_PATH="$CONDA_PREFIX/lib:$LD_LIBRARY_PATH"
export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-0}"
# Pin torch.compile / CUDA-graph cache to local SSD (default ~/.cache/vllm is on NFS).
# Per-host cache: first launch compiles, subsequent launches hit cache.
export VLLM_CACHE_ROOT="${VLLM_CACHE_ROOT:-/tmp/vllm_cache_${USER}}"

# Defaults (match requested: gpu_ids 0,1,2,3, gpu_frac 0.95, batch_size 20, max_bl 40000, max_len 12000)
GPU_IDS="0,1,2,3"
GPU_MEMORY_UTILIZATION="0.95"
MAX_NUM_SEQS="20"
PLANNER_PORT_ARG=""
MAX_MODEL_LEN_ARG=""
MAX_BATCH_TOKENS_ARG=""
KV_CACHE_DTYPE_ARG=""
VLLM_DTYPE_ARG=""
ENABLE_LMCACHE=false
ENABLE_LMCACHE_MP=false
AUTO_TUNE=false
FAST_START=false
MAX_CUDAGRAPH_CAPTURE_SIZE_ARG=""
CUDAGRAPH_CAPTURE_SIZES_ARG=""
CACHE_ROOT_ARG=""

# Default max_len and max_bl (overridden by args or .env)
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
        --kv-cache-dtype|--kv_cache_dtype)
            KV_CACHE_DTYPE_ARG="${2:?Error: --kv-cache-dtype requires a value (e.g. auto or fp8)}"
            shift 2
            ;;
        --dtype)
            VLLM_DTYPE_ARG="${2:?Error: --dtype requires a value (e.g. auto, float16, bfloat16)}"
            shift 2
            ;;
        --lmcache)
            ENABLE_LMCACHE=true
            shift
            ;;
        --lmcache-mp|--lmcache_mp)
            ENABLE_LMCACHE_MP=true
            shift
            ;;
        --auto)
            AUTO_TUNE=true
            shift
            ;;
        --fast_start|--fast-start)
            FAST_START=true
            shift
            ;;
        --max_cudagraph|--max-cudagraph)
            MAX_CUDAGRAPH_CAPTURE_SIZE_ARG="${2:?Error: --max_cudagraph requires a value (e.g. 32)}"
            shift 2
            ;;
        --cudagraph_sizes|--cudagraph-sizes)
            CUDAGRAPH_CAPTURE_SIZES_ARG="${2:?Error: --cudagraph_sizes requires a comma-separated list (e.g. 1,2,4,8,16,32)}"
            shift 2
            ;;
        --cache_root|--cache-root)
            CACHE_ROOT_ARG="${2:?Error: --cache_root requires a path}"
            shift 2
            ;;
        -h|--help)
            echo "Usage: $0 [OPTIONS]"
            echo "  --gpu_ids IDS     Comma-separated GPU IDs (default: 0,1,2,3)"
            echo "  --gpu_frac FRAC   GPU memory utilization 0..1 (default: 0.95)"
            echo "  --batch_size N    vLLM max-num-seqs (default: 20)"
            echo "  --port PORT       Policy port (default: 8000)"
            echo "  --max_len N       vLLM max-model-len override (default: 12000)"
            echo "  --max_bl N        vLLM max-num-batched-tokens (default: 40000)"
            echo "  --kv-cache-dtype DTYPE"
            echo "                    vLLM KV cache dtype (default: auto; e.g. fp8)"
            echo "  --dtype DTYPE    vLLM compute dtype (default: auto; fp8 KV auto-promotes to bfloat16)"
            echo "  --lmcache         Enable LMCache in-process KV offload/reuse"
            echo "  --lmcache-mp      Enable LMCache shared MP connector; start lmcache server first"
            echo "  --auto            Auto-tune batch_size/max_bl from GPU free memory"
            echo "  --fast_start      Faster compiled startup: cap CUDA graph capture at 32 unless overridden"
            echo "  --max_cudagraph N Cap CUDA graph capture size (e.g. 32 instead of large batch sizes)"
            echo "  --cudagraph_sizes CSV"
            echo "                    Explicit CUDA graph sizes, e.g. 1,2,4,8,16,32"
            echo "  --cache_root PATH vLLM cache root (default: /tmp/vllm_cache_\$USER)"
            echo "Example: $0 --gpu_ids 0,1,2,3 --auto"
            echo "Example: $0 --gpu_ids 0 --fast_start --batch_size 32 --max_len 12000"
            echo "Example: $0 --gpu_ids 0 --cudagraph_sizes 1,2,4,8,16,24,32"
            echo "Example: LMCACHE_MP_PORT=5555 $0 --gpu_ids 0,1,2,3 --lmcache-mp"
            echo "Example: $0 --gpu_ids 0,1,2,3 --gpu_frac 0.95 --batch_size 20 --max_bl 40000 --max_len 12000"
            exit 0
            ;;
        *)
            echo "❌ Error: Unknown option '$1'. Use --help for usage."
            exit 1
            ;;
    esac
done

if [ "$ENABLE_LMCACHE" = true ] && [ "$ENABLE_LMCACHE_MP" = true ]; then
    echo "❌ Error: --lmcache and --lmcache-mp are mutually exclusive."
    exit 1
fi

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
if [ -n "$KV_CACHE_DTYPE_ARG" ] && ! [[ "$KV_CACHE_DTYPE_ARG" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
    echo "❌ Error: --kv-cache-dtype must be a vLLM dtype token (got: $KV_CACHE_DTYPE_ARG)"
    exit 1
fi
if [ -n "$VLLM_DTYPE_ARG" ] && ! [[ "$VLLM_DTYPE_ARG" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
    echo "❌ Error: --dtype must be a vLLM dtype token (got: $VLLM_DTYPE_ARG)"
    exit 1
fi
if [ -n "$MAX_CUDAGRAPH_CAPTURE_SIZE_ARG" ] && ! [[ "$MAX_CUDAGRAPH_CAPTURE_SIZE_ARG" =~ ^[0-9]+$ ]]; then
    echo "❌ Error: --max_cudagraph must be a non-negative integer (got: $MAX_CUDAGRAPH_CAPTURE_SIZE_ARG)"
    exit 1
fi
if [ -n "$CUDAGRAPH_CAPTURE_SIZES_ARG" ] && ! [[ "$CUDAGRAPH_CAPTURE_SIZES_ARG" =~ ^[1-9][0-9]*(,[1-9][0-9]*)*$ ]]; then
    echo "❌ Error: --cudagraph_sizes must be comma-separated positive integers (got: $CUDAGRAPH_CAPTURE_SIZES_ARG)"
    exit 1
fi
if [ -n "$MAX_CUDAGRAPH_CAPTURE_SIZE_ARG" ] && [ -n "$CUDAGRAPH_CAPTURE_SIZES_ARG" ]; then
    echo "❌ Error: --max_cudagraph and --cudagraph_sizes are mutually exclusive"
    exit 1
fi

# Count number of GPUs for tensor parallelism
TENSOR_PARALLEL_SIZE=$(echo "$GPU_IDS" | tr ',' '\n' | wc -l)

# Validate tensor parallel size compatibility with model architecture
# Qwen3-VL-32B-Instruct-AWQ has 64 attention heads; tensor parallel size must divide 64
MODEL_ATTENTION_HEADS=64
if [ $((MODEL_ATTENTION_HEADS % TENSOR_PARALLEL_SIZE)) -ne 0 ]; then
    echo "❌ Error: Tensor parallel size ($TENSOR_PARALLEL_SIZE) is incompatible with model architecture"
    echo "   The model has $MODEL_ATTENTION_HEADS attention heads, which must be divisible by tensor parallel size"
    echo "   Valid tensor parallel sizes: 1, 2, 4, 8, 16, 32, 64"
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

vllm_import_auto_restart_env
[ -n "$CACHE_ROOT_ARG" ] && VLLM_CACHE_ROOT="$CACHE_ROOT_ARG"
export VLLM_CACHE_ROOT
mkdir -p "$VLLM_CACHE_ROOT" 2>/dev/null || true
export VLLM_DEEP_GEMM_WARMUP="${VLLM_DEEP_GEMM_WARMUP:-relax}"

if [ "$FAST_START" = true ] && [ -z "$MAX_CUDAGRAPH_CAPTURE_SIZE_ARG" ] && [ -z "$CUDAGRAPH_CAPTURE_SIZES_ARG" ]; then
    MAX_CUDAGRAPH_CAPTURE_SIZE_ARG="32"
fi

# KV cache dtype: CLI overrides env/default, then pass one resolved value to vLLM.
VLLM_KV_CACHE_DTYPE=${VLLM_KV_CACHE_DTYPE:-auto}
[ -n "$KV_CACHE_DTYPE_ARG" ] && VLLM_KV_CACHE_DTYPE="$KV_CACHE_DTYPE_ARG"
VLLM_DTYPE=${VLLM_DTYPE:-auto}
[ -n "$VLLM_DTYPE_ARG" ] && VLLM_DTYPE="$VLLM_DTYPE_ARG"
if [[ "$VLLM_KV_CACHE_DTYPE" == fp8* ]] && [ "$VLLM_DTYPE" = "auto" ]; then
    # FA3 requires BF16 output when the attention inputs come from an FP8 KV cache.
    VLLM_DTYPE="bfloat16"
elif [[ "$VLLM_KV_CACHE_DTYPE" == fp8* ]] && [ "$VLLM_DTYPE" != "bfloat16" ] && [ "$VLLM_DTYPE" != "bf16" ]; then
    echo "❌ Error: --kv-cache-dtype ${VLLM_KV_CACHE_DTYPE} requires --dtype bfloat16 for vLLM FlashAttention."
    echo "   Omit --dtype to let this launcher set bfloat16 automatically."
    exit 1
fi

# Model (vLLM auto-detects dtype/quantization from model config)
PLANNER_MODEL="QuantTrio/Qwen3-VL-32B-Instruct-AWQ"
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

OSWORLD_VLLM_AUTO_RESTART_ATTEMPT="${OSWORLD_VLLM_AUTO_RESTART_ATTEMPT:-0}"
OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS="${OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS:-5}"
if [ -n "$PLANNER_PORT_ARG" ]; then
    PLANNER_PORT=$PLANNER_PORT_ARG
else
    PLANNER_PORT=${PLANNER_PORT:-8000}
fi
set_policy_pid_file

echo "🚀 Starting Policy vLLM server (Qwen3-VL-32B-Instruct-AWQ)..."
echo "📦 Model: $PLANNER_MODEL"
echo "🎮 GPU IDs: $GPU_IDS"
echo "🔧 Tensor Parallel Size: $TENSOR_PARALLEL_SIZE"
echo "🧠 GPU Memory Utilization: $GPU_MEMORY_UTILIZATION"
echo "📊 Max Num Seqs: $MAX_NUM_SEQS"
echo "📏 Max Model Len: $VLLM_MAX_MODEL_LEN_GTA1"
echo "🗂️  HF Home: $HF_HOME (HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-0})"
echo "🔌 Port: $PLANNER_PORT"
echo "🗃️  vLLM Cache Root: $VLLM_CACHE_ROOT"
echo "🔥 DeepGEMM warmup: $VLLM_DEEP_GEMM_WARMUP"
echo "🧮 vLLM quantization: awq_marlin"
echo "🧮 vLLM dtype: $VLLM_DTYPE"
echo "📦 KV cache dtype: $VLLM_KV_CACHE_DTYPE"
echo "📦 LMCache enabled: ${ENABLE_LMCACHE}"
echo "📦 LMCache MP enabled: ${ENABLE_LMCACHE_MP}"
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
if [ "$ENABLE_LMCACHE" = true ]; then
    export LMCACHE_USE_EXPERIMENTAL="${LMCACHE_USE_EXPERIMENTAL:-True}"
    if [ -z "${LMCACHE_CONFIG_FILE:-}" ]; then
        export LMCACHE_CHUNK_SIZE="${LMCACHE_CHUNK_SIZE:-256}"
        export LMCACHE_LOCAL_CPU="${LMCACHE_LOCAL_CPU:-True}"
        export LMCACHE_MAX_LOCAL_CPU_SIZE="${LMCACHE_MAX_LOCAL_CPU_SIZE:-10.0}"
    fi
    VLLM_EXTRA_ARGS+=(--kv-transfer-config '{"kv_connector":"LMCacheConnectorV1","kv_role":"kv_both"}')
    echo "📦 LMCache: enabled (connector=LMCacheConnectorV1, config=${LMCACHE_CONFIG_FILE:-env defaults}, max_local_cpu_size=${LMCACHE_MAX_LOCAL_CPU_SIZE:-config} GiB)"
elif [ "$ENABLE_LMCACHE_MP" = true ]; then
    export LMCACHE_USE_EXPERIMENTAL="${LMCACHE_USE_EXPERIMENTAL:-True}"
    export LMCACHE_MP_HOST="${LMCACHE_MP_HOST:-tcp://localhost}"
    if [[ "$LMCACHE_MP_HOST" != *://* ]]; then
        export LMCACHE_MP_HOST="tcp://${LMCACHE_MP_HOST}"
    fi
    export LMCACHE_MP_PORT="${LMCACHE_MP_PORT:-5555}"
    LMCACHE_MP_KV_CONFIG="$(
        python3 -c 'import json, os
cfg = {
    "kv_connector": "LMCacheMPConnector",
    "kv_role": "kv_both",
    "kv_connector_module_path": "lmcache.integration.vllm.lmcache_mp_connector",
    "kv_connector_extra_config": {},
}
server_urls = os.environ.get("LMCACHE_MP_SERVER_URLS", "").strip()
if server_urls:
    cfg["kv_connector_extra_config"]["lmcache.mp.server_urls"] = server_urls
else:
    cfg["kv_connector_extra_config"]["lmcache.mp.host"] = os.environ["LMCACHE_MP_HOST"]
    port = os.environ["LMCACHE_MP_PORT"].strip() or "5555"
    try:
        port = int(port)
    except ValueError:
        pass
    cfg["kv_connector_extra_config"]["lmcache.mp.port"] = port
if os.environ.get("LMCACHE_MP_MQ_TIMEOUT", "").strip():
    cfg["kv_connector_extra_config"]["lmcache.mp.mq_timeout"] = float(os.environ["LMCACHE_MP_MQ_TIMEOUT"])
if os.environ.get("LMCACHE_MP_HEARTBEAT_INTERVAL", "").strip():
    cfg["kv_connector_extra_config"]["lmcache.mp.heartbeat_interval"] = float(os.environ["LMCACHE_MP_HEARTBEAT_INTERVAL"])
print(json.dumps(cfg, separators=(",", ":")))'
    )"
    VLLM_EXTRA_ARGS+=(--kv-transfer-config "$LMCACHE_MP_KV_CONFIG")
    if [ -n "${LMCACHE_MP_SERVER_URLS:-}" ]; then
        echo "📦 LMCache: enabled (connector=LMCacheMPConnector, servers=${LMCACHE_MP_SERVER_URLS})"
    else
        echo "📦 LMCache: enabled (connector=LMCacheMPConnector, server=${LMCACHE_MP_HOST}:${LMCACHE_MP_PORT})"
    fi
else
    echo "📦 LMCache: disabled"
fi

VLLM_STARTUP_ARGS=()
if [ -n "$CUDAGRAPH_CAPTURE_SIZES_ARG" ]; then
    IFS=',' read -r -a _CUDAGRAPH_CAPTURE_SIZES <<< "$CUDAGRAPH_CAPTURE_SIZES_ARG"
    VLLM_STARTUP_ARGS+=(--cudagraph-capture-sizes "${_CUDAGRAPH_CAPTURE_SIZES[@]}")
    echo "⚡ CUDA graph capture sizes: $CUDAGRAPH_CAPTURE_SIZES_ARG"
elif [ -n "$MAX_CUDAGRAPH_CAPTURE_SIZE_ARG" ]; then
    VLLM_STARTUP_ARGS+=(--max-cudagraph-capture-size "$MAX_CUDAGRAPH_CAPTURE_SIZE_ARG")
    echo "⚡ Max CUDA graph capture size: $MAX_CUDAGRAPH_CAPTURE_SIZE_ARG"
fi

if [ "$ENABLE_LMCACHE_MP" = true ] && [ "${LMCACHE_MP_SKIP_PREFLIGHT:-0}" != "1" ]; then
    LMCACHE_MP_PREFLIGHT_TIMEOUT="${LMCACHE_MP_PREFLIGHT_TIMEOUT:-3}"
    if ! python3 -c 'import os, socket, sys, urllib.parse

timeout = float(os.environ.get("LMCACHE_MP_PREFLIGHT_TIMEOUT", "3"))
server_urls = os.environ.get("LMCACHE_MP_SERVER_URLS", "").strip()
if server_urls:
    targets = [url.strip() for url in server_urls.split(",") if url.strip()]
else:
    host = os.environ.get("LMCACHE_MP_HOST", "tcp://localhost")
    port = os.environ.get("LMCACHE_MP_PORT", "5555")
    targets = [f"{host}:{port}"]

errors = []
for target in targets:
    parsed = urllib.parse.urlparse(target if "://" in target else f"tcp://{target}")
    host = parsed.hostname
    port = parsed.port
    if not host or port is None:
        errors.append(f"{target}: invalid host/port")
        continue
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError as exc:
        errors.append(f"{target}: {exc}")

if errors:
    print("❌ LMCache MP preflight failed; server is not reachable:", file=sys.stderr)
    for error in errors:
        print(f"   {error}", file=sys.stderr)
    print("Start it first, for example:", file=sys.stderr)
    print("   conda run -n osworld lmcache server --host 0.0.0.0 --port 5555 --l1-size-gb 50 --eviction-policy LRU --chunk-size 256", file=sys.stderr)
    print("Or set LMCACHE_MP_HOST/LMCACHE_MP_PORT to the host running that server.", file=sys.stderr)
    sys.exit(1)
'; then
        exit 1
    fi
fi

# Start vLLM server for policy on specified GPUs
vllm_require_nvidia_gpu_visibility "$POLICY_SERVICE_NAME" "$GPU_IDS" || exit 1
vllm_acquire_gpu_startup_locks "$POLICY_SERVICE_NAME" "$GPU_IDS" || exit 1
vllm_prepare_port_for_launch "$POLICY_SERVICE_NAME" "$PLANNER_PORT" "$POLICY_PID_FILE" "$POLICY_PGID_FILE" || exit 1

POLICY_LOG_FILE="${_VLLM_CONFIG_DIR}/$(hostname -s)_${PLANNER_PORT}.log"
if [ "${OSWORLD_VLLM_AUTO_RESTART_APPEND_LOG:-0}" = "1" ] && [ -f "$POLICY_LOG_FILE" ]; then
    {
        echo ""
        echo "===== policy vLLM auto-restart attempt ${OSWORLD_VLLM_AUTO_RESTART_ATTEMPT} at $(date -Iseconds) ====="
    } >> "$POLICY_LOG_FILE"
else
    vllm_rotate_log_before_truncate "$POLICY_LOG_FILE"
    : > "$POLICY_LOG_FILE"
fi
VLLM_LAUNCH_LOG_OFFSET="$(wc -c <"$POLICY_LOG_FILE" 2>/dev/null || echo 0)"
MM_CACHE_ASSERTION_MARKER="${POLICY_PID_FILE%.pid}.mm_cache_assertion"
rm -f "$MM_CACHE_ASSERTION_MARKER"

CUDA_VISIBLE_DEVICES=${GPU_IDS} setsid vllm serve ${PLANNER_MODEL} \
    --host 0.0.0.0 \
    --port ${PLANNER_PORT} \
    --trust-remote-code \
    --served-model-name ${PLANNER_MODEL} \
    --limit-mm-per-prompt "$(vllm_qwen3_vl_dummy_profile_json)" \
    --tensor-parallel-size ${TENSOR_PARALLEL_SIZE} \
    --gpu-memory-utilization ${GPU_MEMORY_UTILIZATION} \
    --enable-prefix-caching \
    --enable-chunked-prefill \
    --load-format fastsafetensors \
    --quantization awq_marlin \
    --max-num-seqs ${MAX_NUM_SEQS} \
    --max-model-len ${VLLM_MAX_MODEL_LEN_GTA1} \
    --dtype ${VLLM_DTYPE} \
    --kv-cache-dtype ${VLLM_KV_CACHE_DTYPE} \
    "${VLLM_STARTUP_ARGS[@]}" \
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
vllm_watch_mm_cache_assertion "$POLICY_LOG_FILE" "$VLLM_LAUNCH_LOG_OFFSET" "$POLICY_PID_FILE" "$POLICY_PGID_FILE" "$POLICY_SERVICE_NAME" "$MM_CACHE_ASSERTION_MARKER" &
_MM_CACHE_WATCHDOG_PID=$!

# Save full resolved vLLM config to persistent NFS location for run_multienv_gta1.py
_HOSTNAME="$(hostname -s)"
_CONFIG_FILE="${_VLLM_CONFIG_DIR}/${_HOSTNAME}_${PLANNER_PORT}.json"
EXTRA_ARGS_JSON_ESCAPED="${VLLM_EXTRA_ARGS[*]}"
EXTRA_ARGS_JSON_ESCAPED="${EXTRA_ARGS_JSON_ESCAPED//\\/\\\\}"
EXTRA_ARGS_JSON_ESCAPED="${EXTRA_ARGS_JSON_ESCAPED//\"/\\\"}"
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
    "dtype": "${VLLM_DTYPE}",
    "kv_cache_dtype": "${VLLM_KV_CACHE_DTYPE}",
    "lmcache_enabled": ${ENABLE_LMCACHE},
    "lmcache_mp_enabled": ${ENABLE_LMCACHE_MP},
    "lmcache_config_file": "${LMCACHE_CONFIG_FILE:-}",
    "enable_prefix_caching": true,
    "enable_chunked_prefill": true,
    "load_format": "fastsafetensors",
    "quantization": "awq_marlin",
    "vllm_cache_root": "${VLLM_CACHE_ROOT}",
    "deep_gemm_warmup": "${VLLM_DEEP_GEMM_WARMUP}",
    "fast_start": ${FAST_START},
    "auto_restart_attempt": ${OSWORLD_VLLM_AUTO_RESTART_ATTEMPT},
    "startup_args": "${VLLM_STARTUP_ARGS[*]}",
    "extra_args": "${EXTRA_ARGS_JSON_ESCAPED}",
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
kill "$_MM_CACHE_WATCHDOG_PID" 2>/dev/null; wait "$_MM_CACHE_WATCHDOG_PID" 2>/dev/null || true

if [ "$EXIT_CODE" -eq 137 ] || [ "$EXIT_CODE" -eq 9 ]; then
    echo "⚠️ Policy vLLM exited via SIGKILL (likely OOM/resource kill)."
fi

MM_CACHE_ASSERTION_RESTART=false
if [ -f "$MM_CACHE_ASSERTION_MARKER" ] || vllm_log_has_mm_cache_assertion "$POLICY_LOG_FILE" "$VLLM_LAUNCH_LOG_OFFSET"; then
    MM_CACHE_ASSERTION_RESTART=true
fi
rm -f "$MM_CACHE_ASSERTION_MARKER"

if [ "$MM_CACHE_ASSERTION_RESTART" = true ]; then
    if [ "$OSWORLD_VLLM_AUTO_RESTART_ATTEMPT" -ge "$OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS" ]; then
        echo "Policy vLLM auto-restart limit reached (${OSWORLD_VLLM_AUTO_RESTART_ATTEMPT}/${OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS}); not restarting."
    else
        NEXT_RESTART_ATTEMPT=$((OSWORLD_VLLM_AUTO_RESTART_ATTEMPT + 1))
        echo "Policy vLLM hit multimodal cache assertion; auto-restarting with MM processor cache disabled (attempt ${NEXT_RESTART_ATTEMPT}/${OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS})."
        echo "Keeping KV, batch, max_bl, and GPU settings unchanged because this is not an OOM."

        VLLM_MM_PROCESSOR_CACHE_GB="0"
        RESTART_ARGS=(
            --gpu_ids "$GPU_IDS"
            --gpu_frac "$GPU_MEMORY_UTILIZATION"
            --batch_size "$MAX_NUM_SEQS"
            --port "$PLANNER_PORT"
            --max_len "$VLLM_MAX_MODEL_LEN_GTA1"
        )
        [ -n "$VLLM_MAX_NUM_BATCHED_TOKENS" ] && RESTART_ARGS+=(--max_bl "$VLLM_MAX_NUM_BATCHED_TOKENS")
        [ -n "$VLLM_KV_CACHE_DTYPE" ] && RESTART_ARGS+=(--kv-cache-dtype "$VLLM_KV_CACHE_DTYPE")
        [ -n "$VLLM_DTYPE" ] && RESTART_ARGS+=(--dtype "$VLLM_DTYPE")
        [ "$ENABLE_LMCACHE" = true ] && RESTART_ARGS+=(--lmcache)
        [ "$ENABLE_LMCACHE_MP" = true ] && RESTART_ARGS+=(--lmcache-mp)
        [ "$FAST_START" = true ] && RESTART_ARGS+=(--fast_start)
        [ -n "$MAX_CUDAGRAPH_CAPTURE_SIZE_ARG" ] && RESTART_ARGS+=(--max_cudagraph "$MAX_CUDAGRAPH_CAPTURE_SIZE_ARG")
        [ -n "$CUDAGRAPH_CAPTURE_SIZES_ARG" ] && RESTART_ARGS+=(--cudagraph_sizes "$CUDAGRAPH_CAPTURE_SIZES_ARG")
        [ -n "$VLLM_CACHE_ROOT" ] && RESTART_ARGS+=(--cache_root "$VLLM_CACHE_ROOT")

        stop_policy_from_pid_file "mm-cache-auto-restart"
        export VLLM_MM_PROCESSOR_CACHE_GB
        [ -n "$VLLM_KV_CACHE_MEMORY_GB" ] && export VLLM_KV_CACHE_MEMORY_GB
        export OSWORLD_VLLM_AUTO_RESTART_ATTEMPT="$NEXT_RESTART_ATTEMPT"
        export OSWORLD_VLLM_AUTO_RESTART_APPEND_LOG=1
        exec "$0" "${RESTART_ARGS[@]}"
    fi
elif vllm_should_restart_after_exit "$POLICY_LOG_FILE" "$EXIT_CODE" "$VLLM_LAUNCH_LOG_OFFSET"; then
    vllm_print_restart_diagnostics "$POLICY_SERVICE_NAME" "$POLICY_LOG_FILE" "$EXIT_CODE" "$VLLM_LAUNCH_LOG_OFFSET" "$POLICY_VLLM_PID" "$POLICY_VLLM_PGID" "$GPU_IDS" | tee -a "$POLICY_LOG_FILE" || true
    if [ "$OSWORLD_VLLM_AUTO_RESTART_ATTEMPT" -ge "$OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS" ]; then
        echo "Policy vLLM auto-restart limit reached (${OSWORLD_VLLM_AUTO_RESTART_ATTEMPT}/${OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS}); not restarting."
    else
        NEXT_RESTART_ATTEMPT=$((OSWORLD_VLLM_AUTO_RESTART_ATTEMPT + 1))
        echo "Policy vLLM died with EngineDead/OOM symptoms; auto-restarting with lower memory pressure (attempt ${NEXT_RESTART_ATTEMPT}/${OSWORLD_VLLM_AUTO_RESTART_MAX_ATTEMPTS})."

        vllm_downscale_int_var MAX_NUM_SEQS "${OSWORLD_VLLM_AUTO_RESTART_MIN_BATCH_SIZE:-1}" "${OSWORLD_VLLM_AUTO_RESTART_BATCH_PERCENT:-75}" "policy --batch_size"
        vllm_downscale_int_var VLLM_MAX_NUM_BATCHED_TOKENS "${OSWORLD_VLLM_AUTO_RESTART_MIN_MAX_BL:-1024}" "${OSWORLD_VLLM_AUTO_RESTART_MAX_BL_PERCENT:-75}" "policy --max_bl"
        if [ -n "$VLLM_KV_CACHE_MEMORY_BYTES" ]; then
            vllm_downscale_int_var VLLM_KV_CACHE_MEMORY_BYTES "${OSWORLD_VLLM_AUTO_RESTART_MIN_KV_BYTES:-1073741824}" "${OSWORLD_VLLM_AUTO_RESTART_KV_PERCENT:-80}" "policy --kv-cache-memory-bytes"
            export VLLM_KV_CACHE_MEMORY_BYTES
            unset VLLM_KV_CACHE_MEMORY_GB
        elif [ -n "$VLLM_KV_CACHE_MEMORY_GB" ]; then
            vllm_downscale_number_var VLLM_KV_CACHE_MEMORY_GB "${OSWORLD_VLLM_AUTO_RESTART_MIN_KV_GB:-1}" "${OSWORLD_VLLM_AUTO_RESTART_KV_PERCENT:-80}" "policy VLLM_KV_CACHE_MEMORY_GB"
            unset VLLM_KV_CACHE_MEMORY_BYTES
        fi
        vllm_downscale_number_var VLLM_MM_PROCESSOR_CACHE_GB "${OSWORLD_VLLM_AUTO_RESTART_MIN_MM_GB:-1}" "${OSWORLD_VLLM_AUTO_RESTART_MM_PERCENT:-75}" "policy VLLM_MM_PROCESSOR_CACHE_GB"
        vllm_downscale_number_var GPU_MEMORY_UTILIZATION "${OSWORLD_VLLM_AUTO_RESTART_MIN_GPU_FRAC:-0.20}" "${OSWORLD_VLLM_AUTO_RESTART_GPU_FRAC_PERCENT:-90}" "policy --gpu_frac"

        RESTART_ARGS=(
            --gpu_ids "$GPU_IDS"
            --gpu_frac "$GPU_MEMORY_UTILIZATION"
            --batch_size "$MAX_NUM_SEQS"
            --port "$PLANNER_PORT"
            --max_len "$VLLM_MAX_MODEL_LEN_GTA1"
        )
        [ -n "$VLLM_MAX_NUM_BATCHED_TOKENS" ] && RESTART_ARGS+=(--max_bl "$VLLM_MAX_NUM_BATCHED_TOKENS")
        [ -n "$VLLM_KV_CACHE_DTYPE" ] && RESTART_ARGS+=(--kv-cache-dtype "$VLLM_KV_CACHE_DTYPE")
        [ -n "$VLLM_DTYPE" ] && RESTART_ARGS+=(--dtype "$VLLM_DTYPE")
        [ "$ENABLE_LMCACHE" = true ] && RESTART_ARGS+=(--lmcache)
        [ "$ENABLE_LMCACHE_MP" = true ] && RESTART_ARGS+=(--lmcache-mp)
        [ "$FAST_START" = true ] && RESTART_ARGS+=(--fast_start)
        [ -n "$MAX_CUDAGRAPH_CAPTURE_SIZE_ARG" ] && RESTART_ARGS+=(--max_cudagraph "$MAX_CUDAGRAPH_CAPTURE_SIZE_ARG")
        [ -n "$CUDAGRAPH_CAPTURE_SIZES_ARG" ] && RESTART_ARGS+=(--cudagraph_sizes "$CUDAGRAPH_CAPTURE_SIZES_ARG")
        [ -n "$VLLM_CACHE_ROOT" ] && RESTART_ARGS+=(--cache_root "$VLLM_CACHE_ROOT")

        stop_policy_from_pid_file "auto-restart"
        [ -n "$VLLM_KV_CACHE_MEMORY_GB" ] && export VLLM_KV_CACHE_MEMORY_GB
        [ -n "$VLLM_MM_PROCESSOR_CACHE_GB" ] && export VLLM_MM_PROCESSOR_CACHE_GB
        export OSWORLD_VLLM_AUTO_RESTART_ATTEMPT="$NEXT_RESTART_ATTEMPT"
        export OSWORLD_VLLM_AUTO_RESTART_APPEND_LOG=1
        exec "$0" "${RESTART_ARGS[@]}"
    fi
fi

stop_policy_from_pid_file "exit"

exit "$EXIT_CODE"
