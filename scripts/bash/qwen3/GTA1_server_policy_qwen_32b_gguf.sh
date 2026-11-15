#!/bin/bash

# llama.cpp server configuration for GTA1 Policy Model
# Uses Qwen/Qwen3-VL-32B-Instruct-GGUF through llama-server.
#
# Example:
#   ./scripts/bash/qwen3/GTA1_server_policy_qwen_32b_gguf.sh --gpu_ids 0,1,2,3 --port 8000
#
# If llama-server is not on PATH, set:
#   export LLAMA_SERVER_BIN=/path/to/llama.cpp/build/bin/llama-server

set -eo pipefail

_OSWORLD_LAUNCH_CMD="$0 $*"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PARENT_DIR="$(cd "$SCRIPT_DIR/../../.." && pwd)"
UTILS_FILE="$SCRIPT_DIR/../vllm_launch_utils.sh"

if [ -f "$UTILS_FILE" ]; then
    # Reuse the repo's safe port/tunnel helpers where they are backend-agnostic.
    source "$UTILS_FILE"
fi

set +u
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a
    source "$SCRIPT_DIR/.env"
    set +a
elif [ -f "$PARENT_DIR/.env" ]; then
    set -a
    source "$PARENT_DIR/.env"
    set +a
fi
set -u

MODEL_REPO="${OSWORLD_LLAMA_MODEL_REPO:-Qwen/Qwen3-VL-32B-Instruct-GGUF}"
MODEL_QUANT="${OSWORLD_LLAMA_MODEL_QUANT:-Q4_K_M}"
MODEL_ALIAS="${OSWORLD_LLAMA_MODEL_ALIAS:-Qwen/Qwen3-VL-32B-Instruct-GGUF}"
GPU_IDS="${GPU_IDS:-0,1,2,3}"
HOST="${OSWORLD_LLAMA_HOST:-0.0.0.0}"
PORT="${PLANNER_PORT:-8000}"
CTX_SIZE="${OSWORLD_LLAMA_CTX_SIZE:-16384}"
PARALLEL="${OSWORLD_LLAMA_PARALLEL:-4}"
BATCH_SIZE="${OSWORLD_LLAMA_BATCH_SIZE:-2048}"
UBATCH_SIZE="${OSWORLD_LLAMA_UBATCH_SIZE:-512}"
GPU_LAYERS="${OSWORLD_LLAMA_GPU_LAYERS:-auto}"
SPLIT_MODE="${OSWORLD_LLAMA_SPLIT_MODE:-layer}"
CACHE_TYPE_K="${OSWORLD_LLAMA_CACHE_TYPE_K:-f16}"
CACHE_TYPE_V="${OSWORLD_LLAMA_CACHE_TYPE_V:-f16}"
TEMP="${OSWORLD_LLAMA_TEMP:-0.7}"
TOP_K="${OSWORLD_LLAMA_TOP_K:-20}"
TOP_P="${OSWORLD_LLAMA_TOP_P:-0.8}"
PRESENCE_PENALTY="${OSWORLD_LLAMA_PRESENCE_PENALTY:-1.5}"
CACHE_DIR="${LLAMA_CACHE:-${OSWORLD_LLAMA_CACHE:-/path/to/workspace/.cache/llama.cpp}}"
LLAMA_SERVER_BIN="${LLAMA_SERVER_BIN:-llama-server}"
OFFLINE=false
ENABLE_MMPROJ=true
MAIN_GPU=""
TENSOR_SPLIT=""
THREADS=""
THREADS_BATCH=""
FLASH_ATTN="${OSWORLD_LLAMA_FLASH_ATTN:-auto}"
EXTRA_ARGS=()

CONFIG_DIR="${PARENT_DIR}/.vllm_server_configs"
mkdir -p "$CONFIG_DIR"

PID_FILE="/tmp/osworld_llama_policy_${PORT}.pid"
PGID_FILE="${PID_FILE%.pid}.pgid"
SERVER_PID=""
SERVER_PGID=""
TAIL_PID=""

usage() {
    cat <<EOF
Usage: $0 [OPTIONS] [-- extra llama-server args]

Starts a llama.cpp OpenAI-compatible policy server for:
  ${MODEL_REPO}:${MODEL_QUANT}

Options:
  --gpu_ids IDS          Comma-separated GPU IDs (default: ${GPU_IDS})
  --port PORT            Planner API port (default: ${PORT})
  --host HOST            Bind host (default: ${HOST})
  --repo REPO            Hugging Face GGUF repo (default: ${MODEL_REPO})
  --quant QUANT          GGUF quant tag/file selection for -hf (default: ${MODEL_QUANT})
  --alias NAME           Model ID returned by /v1/models (default: ${MODEL_ALIAS})
  --ctx_size N           Context size (default: ${CTX_SIZE})
  --parallel N           llama-server parallel slots (default: ${PARALLEL})
  --batch_size N         Logical batch size (default: ${BATCH_SIZE})
  --ubatch_size N        Physical microbatch size (default: ${UBATCH_SIZE})
  --gpu_layers N         GPU layers: auto, all, or number (default: ${GPU_LAYERS})
  --split_mode MODE      none, layer, row, or tensor (default: ${SPLIT_MODE})
  --main_gpu N           Main GPU for split modes that use one
  --tensor_split CSV     llama.cpp tensor split list
  --cache_type_k TYPE    KV cache K dtype (default: ${CACHE_TYPE_K})
  --cache_type_v TYPE    KV cache V dtype (default: ${CACHE_TYPE_V})
  --cache_dir PATH       LLAMA_CACHE directory (default: ${CACHE_DIR})
  --threads N            llama.cpp CPU threads
  --threads_batch N      llama.cpp batch CPU threads
  --flash_attn VALUE     on, off, or auto (default: ${FLASH_ATTN})
  --offline              Use cached model files only
  --no_mmproj            Disable automatic vision projector loading
  -h, --help             Show this help

Examples:
  $0 --gpu_ids 0,1,2,3 --port 8000
  $0 --quant Q8_0 --gpu_layers all --parallel 2
  $0 --ctx_size 32768 --cache_type_k q8_0 --cache_type_v q8_0
EOF
}

die() {
    echo "Error: $*" >&2
    exit 1
}

is_positive_int() {
    [[ "${1:-}" =~ ^[1-9][0-9]*$ ]]
}

json_escape_string() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

set_pid_files_for_port() {
    PID_FILE="/tmp/osworld_llama_policy_${PORT}.pid"
    PGID_FILE="${PID_FILE%.pid}.pgid"
}

get_pgid() {
    local pid="$1"
    if declare -F vllm_get_pgid >/dev/null 2>&1; then
        vllm_get_pgid "$pid"
    else
        ps -o pgid= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true
    fi
}

pid_cmdline() {
    local pid="$1"
    tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || ps -p "$pid" -o args= 2>/dev/null || true
}

pid_is_llama_server() {
    local pid="$1"
    pid_cmdline "$pid" | grep -qiE '(^|[/[:space:]])llama-server([[:space:]]|$)'
}

pids_on_port() {
    local port="$1"
    if declare -F vllm_pids_on_port >/dev/null 2>&1; then
        vllm_pids_on_port "$port"
        return
    fi
    {
        if command -v ss >/dev/null 2>&1; then
            ss -ltnp "sport = :$port" 2>/dev/null | grep -oE 'pid=[0-9]+' | cut -d= -f2
        fi
        if command -v lsof >/dev/null 2>&1; then
            lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null
        fi
    } | awk 'NF' | sort -u
}

port_in_use() {
    local port="$1"
    if declare -F vllm_port_in_use >/dev/null 2>&1; then
        vllm_port_in_use "$port"
        return
    fi
    ss -ltn "sport = :$port" 2>/dev/null | awk 'NR > 1 {found = 1} END {exit !found}'
}

stop_llama_pid_or_group() {
    local pid="${1:-}"
    local pgid="${2:-}"
    local reason="${3:-stop}"
    local self_pgid=""
    local target="pid"

    [ -n "$pgid" ] || { [ -n "$pid" ] && pgid="$(get_pgid "$pid")"; }
    self_pgid="$(get_pgid "$$")"

    if [ -n "$pgid" ] && [ "$pgid" != "$self_pgid" ]; then
        echo "Stopping llama-server process group (pgid=$pgid, pid=${pid:-unknown}, reason=$reason)..."
        kill -TERM -- "-$pgid" 2>/dev/null || true
        target="group"
    elif [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && pid_is_llama_server "$pid"; then
        echo "Stopping llama-server process (pid=$pid, reason=$reason)..."
        kill -TERM "$pid" 2>/dev/null || true
    else
        return 0
    fi

    for _ in $(seq 1 25); do
        if [ "$target" = "group" ]; then
            kill -0 -- "-$pgid" 2>/dev/null || return 0
        else
            kill -0 "$pid" 2>/dev/null || return 0
        fi
        sleep 0.2
    done

    echo "llama-server did not exit after SIGTERM; forcing SIGKILL."
    if [ "$target" = "group" ]; then
        kill -KILL -- "-$pgid" 2>/dev/null || true
    else
        kill -KILL "$pid" 2>/dev/null || true
    fi
}

stop_llama_from_pid_file() {
    local reason="${1:-stop}"
    local pid=""
    local pgid=""

    [ -f "$PID_FILE" ] && pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    [ -f "$PGID_FILE" ] && pgid="$(cat "$PGID_FILE" 2>/dev/null || true)"

    if [ -n "$pid" ] || [ -n "$pgid" ]; then
        stop_llama_pid_or_group "$pid" "$pgid" "$reason"
    fi
    rm -f "$PID_FILE" "$PGID_FILE"
}

prepare_port_for_launch() {
    local pid=""

    stop_llama_from_pid_file "pre-launch"

    for pid in $(pids_on_port "$PORT"); do
        if pid_is_llama_server "$pid"; then
            echo "Port $PORT is occupied by llama-server pid=$pid; replacing it."
            stop_llama_pid_or_group "$pid" "" "port-$PORT"
        elif declare -F vllm_pid_is_ssh_local_forward_for_port >/dev/null 2>&1 \
            && vllm_pid_is_ssh_local_forward_for_port "$pid" "$PORT"; then
            if [ "${OSWORLD_LLAMA_REPLACE_SSH_TUNNEL_ON_PORT:-1}" = "1" ]; then
                echo "Port $PORT is occupied by SSH local forward pid=$pid; replacing it before local llama-server launch."
                vllm_stop_ssh_forward_pid "$pid" "$PORT" "port-$PORT"
            else
                ps -p "$pid" -o pid,cmd 2>/dev/null || true
                die "port $PORT is held by SSH local forward pid=$pid"
            fi
        else
            ps -p "$pid" -o pid,cmd 2>/dev/null || true
            die "port $PORT is held by non-llama-server pid=$pid; refusing to kill it"
        fi
    done

    if port_in_use "$PORT"; then
        ss -ltnp "sport = :$PORT" 2>/dev/null || true
        die "port $PORT is still occupied after cleanup"
    fi
}

require_nvidia_gpu_visibility() {
    local host=""
    local smi_output=""
    local id=""

    [ "${OSWORLD_LLAMA_SKIP_GPU_PREFLIGHT:-0}" = "1" ] && return 0

    host="$(hostname -s 2>/dev/null || hostname 2>/dev/null || printf 'unknown-host')"
    command -v nvidia-smi >/dev/null 2>&1 || die "nvidia-smi is not available on $host"

    if ! smi_output="$(nvidia-smi -L 2>&1)"; then
        printf '%s\n' "$smi_output" | sed 's/^/nvidia-smi -L: /' >&2
        die "no NVIDIA GPUs visible on $host"
    fi
    printf '%s\n' "$smi_output" | grep -qE '^GPU [0-9]+:' || die "no NVIDIA GPUs visible on $host"

    IFS=',' read -r -a _REQUESTED_GPU_IDS <<< "$GPU_IDS"
    for id in "${_REQUESTED_GPU_IDS[@]}"; do
        if ! [[ "$id" =~ ^[0-9]+$ ]] || ! printf '%s\n' "$smi_output" | grep -qE "^GPU ${id}:"; then
            echo "Visible GPUs:" >&2
            printf '%s\n' "$smi_output" | sed 's/^/  /' >&2
            die "requested GPU ID $id is not visible on $host"
        fi
    done
}

cleanup() {
    echo ""
    echo "Received shutdown signal. Stopping llama.cpp policy server..."
    if [ -n "${TAIL_PID:-}" ]; then
        kill "$TAIL_PID" 2>/dev/null || true
        wait "$TAIL_PID" 2>/dev/null || true
    fi
    stop_llama_pid_or_group "${SERVER_PID:-}" "${SERVER_PGID:-}" "signal"
    rm -f "$PID_FILE" "$PGID_FILE"
    exit 0
}

trap cleanup SIGINT SIGTERM

while [[ $# -gt 0 ]]; do
    case "$1" in
        --gpu_ids)
            GPU_IDS="${2:?Error: --gpu_ids requires a value}"
            shift 2
            ;;
        --port)
            PORT="${2:?Error: --port requires a value}"
            shift 2
            ;;
        --host)
            HOST="${2:?Error: --host requires a value}"
            shift 2
            ;;
        --repo|--model_repo|--model-repo)
            MODEL_REPO="${2:?Error: --repo requires a value}"
            shift 2
            ;;
        --quant|--model_quant|--model-quant)
            MODEL_QUANT="${2:?Error: --quant requires a value}"
            shift 2
            ;;
        --alias|--model_alias|--model-alias)
            MODEL_ALIAS="${2:?Error: --alias requires a value}"
            shift 2
            ;;
        --ctx_size|--ctx-size)
            CTX_SIZE="${2:?Error: --ctx_size requires a value}"
            shift 2
            ;;
        --parallel)
            PARALLEL="${2:?Error: --parallel requires a value}"
            shift 2
            ;;
        --batch_size|--batch-size)
            BATCH_SIZE="${2:?Error: --batch_size requires a value}"
            shift 2
            ;;
        --ubatch_size|--ubatch-size)
            UBATCH_SIZE="${2:?Error: --ubatch_size requires a value}"
            shift 2
            ;;
        --gpu_layers|--gpu-layers)
            GPU_LAYERS="${2:?Error: --gpu_layers requires a value}"
            shift 2
            ;;
        --split_mode|--split-mode)
            SPLIT_MODE="${2:?Error: --split_mode requires a value}"
            shift 2
            ;;
        --main_gpu|--main-gpu)
            MAIN_GPU="${2:?Error: --main_gpu requires a value}"
            shift 2
            ;;
        --tensor_split|--tensor-split)
            TENSOR_SPLIT="${2:?Error: --tensor_split requires a value}"
            shift 2
            ;;
        --cache_type_k|--cache-type-k)
            CACHE_TYPE_K="${2:?Error: --cache_type_k requires a value}"
            shift 2
            ;;
        --cache_type_v|--cache-type-v)
            CACHE_TYPE_V="${2:?Error: --cache_type_v requires a value}"
            shift 2
            ;;
        --cache_dir|--cache-dir)
            CACHE_DIR="${2:?Error: --cache_dir requires a path}"
            shift 2
            ;;
        --threads)
            THREADS="${2:?Error: --threads requires a value}"
            shift 2
            ;;
        --threads_batch|--threads-batch)
            THREADS_BATCH="${2:?Error: --threads_batch requires a value}"
            shift 2
            ;;
        --flash_attn|--flash-attn)
            FLASH_ATTN="${2:?Error: --flash_attn requires a value}"
            shift 2
            ;;
        --offline)
            OFFLINE=true
            shift
            ;;
        --no_mmproj|--no-mmproj)
            ENABLE_MMPROJ=false
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        --)
            shift
            EXTRA_ARGS+=("$@")
            break
            ;;
        *)
            die "unknown option '$1'. Use --help for usage."
            ;;
    esac
done

set_pid_files_for_port

[[ "$GPU_IDS" =~ ^[0-9]+(,[0-9]+)*$ ]] || die "GPU IDs must be comma-separated integers (got: $GPU_IDS)"
[[ "$PORT" =~ ^[0-9]+$ ]] || die "--port must be an integer (got: $PORT)"
is_positive_int "$CTX_SIZE" || die "--ctx_size must be a positive integer (got: $CTX_SIZE)"
is_positive_int "$PARALLEL" || die "--parallel must be a positive integer (got: $PARALLEL)"
is_positive_int "$BATCH_SIZE" || die "--batch_size must be a positive integer (got: $BATCH_SIZE)"
is_positive_int "$UBATCH_SIZE" || die "--ubatch_size must be a positive integer (got: $UBATCH_SIZE)"
[[ "$SPLIT_MODE" =~ ^(none|layer|row|tensor)$ ]] || die "--split_mode must be none, layer, row, or tensor (got: $SPLIT_MODE)"
[[ "$FLASH_ATTN" =~ ^(on|off|auto)$ ]] || die "--flash_attn must be on, off, or auto (got: $FLASH_ATTN)"

if ! command -v "$LLAMA_SERVER_BIN" >/dev/null 2>&1; then
    cat >&2 <<EOF
Error: llama-server not found.

Build a recent llama.cpp with Qwen3-VL/mmproj support, then set LLAMA_SERVER_BIN:
  git clone https://github.com/ggerganov/llama.cpp.git
  cmake -S llama.cpp -B llama.cpp/build -DGGML_CUDA=ON
  cmake --build llama.cpp/build -j --target llama-server
  export LLAMA_SERVER_BIN=/path/to/llama.cpp/build/bin/llama-server
EOF
    exit 1
fi

if command -v module >/dev/null 2>&1; then
    module load cuda/12.9 >/dev/null 2>&1 || true
fi

if [ -n "${CONDA_PREFIX:-}" ]; then
    export LD_LIBRARY_PATH="$CONDA_PREFIX/lib:${LD_LIBRARY_PATH:-}"
fi

export LLAMA_CACHE="$CACHE_DIR"
mkdir -p "$LLAMA_CACHE"

require_nvidia_gpu_visibility
prepare_port_for_launch

HOSTNAME_SHORT="$(hostname -s)"
LOG_FILE="${CONFIG_DIR}/${HOSTNAME_SHORT}_${PORT}_llamacpp.log"
CONFIG_FILE="${CONFIG_DIR}/${HOSTNAME_SHORT}_${PORT}.json"
LAUNCH_CMD_JSON="$(json_escape_string "$_OSWORLD_LAUNCH_CMD")"
: > "$LOG_FILE"

SERVER_ARGS=(
    -hf "${MODEL_REPO}:${MODEL_QUANT}"
    --host "$HOST"
    --port "$PORT"
    --alias "$MODEL_ALIAS"
    --ctx-size "$CTX_SIZE"
    --parallel "$PARALLEL"
    --batch-size "$BATCH_SIZE"
    --ubatch-size "$UBATCH_SIZE"
    --n-gpu-layers "$GPU_LAYERS"
    --split-mode "$SPLIT_MODE"
    --cache-type-k "$CACHE_TYPE_K"
    --cache-type-v "$CACHE_TYPE_V"
    --flash-attn "$FLASH_ATTN"
    --temp "$TEMP"
    --top-k "$TOP_K"
    --top-p "$TOP_P"
    --presence-penalty "$PRESENCE_PENALTY"
)

[ -z "$MAIN_GPU" ] || SERVER_ARGS+=(--main-gpu "$MAIN_GPU")
[ -z "$TENSOR_SPLIT" ] || SERVER_ARGS+=(--tensor-split "$TENSOR_SPLIT")
[ -z "$THREADS" ] || SERVER_ARGS+=(--threads "$THREADS")
[ -z "$THREADS_BATCH" ] || SERVER_ARGS+=(--threads-batch "$THREADS_BATCH")
[ "$OFFLINE" = false ] || SERVER_ARGS+=(--offline)
[ "$ENABLE_MMPROJ" = true ] || SERVER_ARGS+=(--no-mmproj)
SERVER_ARGS+=("${EXTRA_ARGS[@]}")

echo "Starting llama.cpp policy server..."
echo "Model: ${MODEL_REPO}:${MODEL_QUANT}"
echo "Alias: ${MODEL_ALIAS}"
echo "GPU IDs: ${GPU_IDS}"
echo "Host/port: ${HOST}:${PORT}"
echo "Context: ${CTX_SIZE}"
echo "Parallel slots: ${PARALLEL}"
echo "LLAMA_CACHE: ${LLAMA_CACHE}"
echo "Log: ${LOG_FILE}"
echo ""

CUDA_VISIBLE_DEVICES="$GPU_IDS" setsid "$LLAMA_SERVER_BIN" "${SERVER_ARGS[@]}" >> "$LOG_FILE" 2>&1 &
SERVER_PID=$!
SERVER_PGID="$(get_pgid "$SERVER_PID")"
SERVER_PGID_JSON="${SERVER_PGID:-null}"
echo "$SERVER_PID" > "$PID_FILE"
[ -z "$SERVER_PGID" ] || echo "$SERVER_PGID" > "$PGID_FILE"
echo "$_OSWORLD_LAUNCH_CMD" > "${PID_FILE%.pid}.args"

cat > "$CONFIG_FILE" <<LLAMA_CFG_EOF
{
    "service": "policy",
    "backend": "llama.cpp",
    "model": "${MODEL_ALIAS}",
    "model_repo": "${MODEL_REPO}",
    "model_quant": "${MODEL_QUANT}",
    "port": ${PORT},
    "host": "${HOST}",
    "gpu_ids": "${GPU_IDS}",
    "ctx_size": ${CTX_SIZE},
    "parallel": ${PARALLEL},
    "batch_size": ${BATCH_SIZE},
    "ubatch_size": ${UBATCH_SIZE},
    "gpu_layers": "${GPU_LAYERS}",
    "split_mode": "${SPLIT_MODE}",
    "cache_type_k": "${CACHE_TYPE_K}",
    "cache_type_v": "${CACHE_TYPE_V}",
    "llama_cache": "${LLAMA_CACHE}",
    "launch_cmd": "${LAUNCH_CMD_JSON}",
    "hostname": "${HOSTNAME_SHORT}",
    "pid": ${SERVER_PID},
    "pgid": ${SERVER_PGID_JSON},
    "pid_file": "${PID_FILE}",
    "pgid_file": "${PGID_FILE}",
    "log_file": "${LOG_FILE}",
    "started_at": "$(date -Iseconds)"
}
LLAMA_CFG_EOF

echo "llama.cpp policy server started (pid=${SERVER_PID}, pgid=${SERVER_PGID:-unknown})"
echo "Config saved to: ${CONFIG_FILE}"
echo "Use run_gta.sh with PLANNER_PORT=${PORT} and model qwen 32b, or point VLLM_PLANNER_BASE_URL at http://127.0.0.1:${PORT}/v1."
echo ""

tail -f "$LOG_FILE" &
TAIL_PID=$!

wait "$SERVER_PID"
EXIT_CODE=$?
kill "$TAIL_PID" 2>/dev/null || true
wait "$TAIL_PID" 2>/dev/null || true
rm -f "$PID_FILE" "$PGID_FILE"

exit "$EXIT_CODE"
