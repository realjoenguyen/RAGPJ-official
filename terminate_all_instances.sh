#!/bin/bash
# Terminate all running AWS EC2 instances, Docker VMs, and Singularity VMs (containers using happysixd/osworld-docker).
#
# Usage:
#   ./terminate_all_instances.sh                      # Default: non-interactive (terminate without asking)
#   ./terminate_all_instances.sh --wait               # Non-interactive and wait for ALL to be fully terminated
#   ./terminate_all_instances.sh --interactive        # Ask for confirmation before terminating
#   ./terminate_all_instances.sh --ask-pinned         # With --interactive, also ask whether to terminate AWS_PINNED_INSTANCE_ID (if set)
#   ./terminate_all_instances.sh --provider_name aws          # Only AWS EC2 instances
#   ./terminate_all_instances.sh --provider_name docker       # Only Docker VMs
#   ./terminate_all_instances.sh --provider_name singularity  # Only Singularity/Apptainer VMs
#   ./terminate_all_instances.sh --provider_name all          # (default) AWS + Docker + Singularity
#   ./terminate_all_instances.sh --provider_name singularity --singularity_server local    # Only this machine
#   ./terminate_all_instances.sh --provider_name singularity --singularity_server vmhost1 # Only remote (vmhost1)
#   ./terminate_all_instances.sh --provider_name singularity --singularity_server gpu-node11 # Only remote (gpu-node11)
#   ./terminate_all_instances.sh --skip-python-workers        # Do not kill run_multienv_gta1.py workers
#
# Singularity scope (when using --provider_name singularity or all):
#   By default: cleanup runs on the local host and on the remote host in SINGULARITY_SSH_HOST (e.g. vmhost1).
#   --singularity_server local    : terminate Singularity only on this machine.
#   --singularity_server <host>   : terminate Singularity only on that host (e.g. vmhost1, gpu-node11). Uses SSH to <host>.
#
# Docker: uses DOCKER_HOST etc. from the environment (source repo .env for remote Docker). Stops and removes all
# running containers that use the image happysixd/osworld-docker.
# Singularity: kills local apptainer/singularity processes running osworld-docker, and remote ones via SINGULARITY_SSH_HOST.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Load .env so DOCKER_HOST / DOCKER_TLS_VERIFY / DOCKER_CERT_PATH are set for remote Docker
if [ -f "$SCRIPT_DIR/.env" ]; then
    set -a
    source "$SCRIPT_DIR/.env"
    set +a
elif [ -f "$SCRIPT_DIR/.env.site" ]; then
    set -a
    source "$SCRIPT_DIR/.env.site"
    set +a
fi

REGION="${AWS_REGION:-us-west-2}"
FORCE=true
WAIT=false
ASK_PINNED=false
PROVIDER_NAME="all"  # aws, docker, singularity, or all
SINGULARITY_HOST=""  # empty = both; local = this machine only; any hostname = that host only (e.g. vmhost1, gpu-node11)
KILL_PYTHON_WORKERS=true
ORIGINAL_ARGS=("$@")

# Parse arguments
while [ "$#" -gt 0 ]; do
    case "$1" in
        -i|--interactive)
            FORCE=false
            shift
            ;;
        --wait)
            FORCE=true
            WAIT=true
            shift
            ;;
        --ask-pinned)
            ASK_PINNED=true
            shift
            ;;
        --skip-python-workers|--no-python-workers)
            KILL_PYTHON_WORKERS=false
            shift
            ;;
        --provider_name)
            if [ -n "${2:-}" ]; then
                PROVIDER_NAME="$2"
                shift 2
            else
                echo "❌ Error: --provider_name requires a value (aws|docker|singularity|all)" >&2
                exit 1
            fi
            ;;
        --provider_name=*)
            PROVIDER_NAME="${1#*=}"
            shift
            ;;
        --singularity_server|--singularity_host|--singular_server)
            if [ -n "${2:-}" ]; then
                SINGULARITY_HOST="$2"
                shift 2
            else
                echo "❌ Error: --singularity_server requires a value (e.g. local, vmhost1, gpu-node11)" >&2
                exit 1
            fi
            ;;
        --singularity_server=*|--singularity_host=*|--singular_server=*)
            SINGULARITY_HOST="${1#*=}"
            shift
            ;;
        *)
            echo "⚠️  Warning: unknown argument: $1" >&2
            shift
            ;;
    esac
done

case "$PROVIDER_NAME" in
    aws|docker|singularity|all)
        ;;
    *)
        echo "❌ Error: --provider_name must be one of: aws, docker, singularity, all (got: $PROVIDER_NAME)" >&2
        exit 1
        ;;
esac

_is_provider_label_not_singularity_host() {
    local label
    label=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
    case "$label" in
        aws|virtualbox|vmware|docker|azure|singularity|aliyun|volcengine)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

_requested_singularity_host="${SINGULARITY_HOST:-${SINGULARITY_ONLY_HOST:-}}"
if [ "$PROVIDER_NAME" = "singularity" ] && [ -n "$_requested_singularity_host" ] && _is_provider_label_not_singularity_host "$_requested_singularity_host"; then
    echo "⚠️  $_requested_singularity_host is a provider label, not a Singularity host."
    echo "    Skipping Singularity cleanup for this label. Use --provider_name $_requested_singularity_host for provider cleanup."
    exit 0
fi
unset _requested_singularity_host

# So Ctrl+C exits promptly instead of waiting for long-running SSH (e.g. remote Singularity cleanup)
_sig_exit() {
    echo ""
    echo "🛑 Interrupted (Ctrl+C). Exiting."
    exit 130
}
trap _sig_exit INT TERM

# --- Step 0: Kill orphaned Python worker processes ---
# Workers from run_multienv_gta1.py survive Ctrl+C and respawn VMs, so kill
# them BEFORE cleaning up VMs to prevent new VMs from appearing.
_kill_python_workers() {
    local _pids
    _pids=$(pgrep -u "$(id -un)" -f "run_multienv_gta1\.py" 2>/dev/null || true)
    # Filter out pgrep's own PID (and any wrapper that matches)
    if [ -n "$_pids" ]; then
        local _filtered=""
        for _p in $_pids; do
            # Skip if it's this script's own process tree
            [ "$_p" = "$$" ] && continue
            _filtered="$_filtered $_p"
        done
        _pids=$(echo "$_filtered" | xargs)
    fi
    if [ -z "$_pids" ]; then
        return
    fi
    local _count
    _count=$(echo "$_pids" | wc -w)
    echo "🐍 Found $_count Python worker process(es) (run_multienv_gta1.py)."
    echo "⏳ Killing Python workers (to prevent VM respawn)..."
    for _p in $_pids; do kill "$_p" 2>/dev/null || true; done
    sleep 2
    # SIGKILL any survivors
    for _p in $_pids; do kill -9 "$_p" 2>/dev/null || true; done
    sleep 1
    local _remaining
    _remaining=$(pgrep -u "$(id -un)" -f "run_multienv_gta1\.py" 2>/dev/null | wc -w)
    if [ "$_remaining" -gt 0 ] 2>/dev/null; then
        echo "⚠️  $_remaining Python worker(s) still running after SIGKILL."
    else
        echo "✅ All Python workers killed."
    fi
}

# Kill Python workers first by default (regardless of --provider_name), but
# allow callers with their own run-scoped signal handling to skip this host-wide
# pgrep/kill path.
if [ "$KILL_PYTHON_WORKERS" = true ]; then
    _kill_python_workers
else
    echo "🐍 Skipping Python worker cleanup (--skip-python-workers)."
fi

if [ "$PROVIDER_NAME" = "all" ] || [ "$PROVIDER_NAME" = "aws" ]; then
# Show current AWS account (profile + account ID)
AWS_ACCOUNT_DISPLAY="${AWS_PROFILE:-default}"
AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text 2>/dev/null) || AWS_ACCOUNT_ID=""
[ -n "$AWS_ACCOUNT_ID" ] && AWS_ACCOUNT_DISPLAY="$AWS_ACCOUNT_DISPLAY ($AWS_ACCOUNT_ID)"

echo "🔍 Checking instances in region: $REGION"
echo "   AWS account: $AWS_ACCOUNT_DISPLAY"
echo ""

# --- Step 1: Note any instances already shutting down (no wait; they will terminate on their own) ---
SHUTTING_DOWN=$(aws ec2 describe-instances \
    --region "$REGION" \
    --filters "Name=instance-state-name,Values=shutting-down" \
    --query 'Reservations[*].Instances[*].InstanceId' \
    --output text 2>/dev/null || true)

if [ -n "$SHUTTING_DOWN" ]; then
    SHUTTING_COUNT=$(echo "$SHUTTING_DOWN" | wc -w)
    echo "ℹ️  Found $SHUTTING_COUNT instance(s) already shutting down (will terminate shortly)."
    echo ""
fi

# --- Step 2: Find any still running instances ---
INSTANCE_IDS=$(aws ec2 describe-instances \
    --region "$REGION" \
    --filters "Name=instance-state-name,Values=running,pending,stopping" \
    --query 'Reservations[*].Instances[*].InstanceId' \
    --output text)

PINNED_INSTANCE_ID="${AWS_PINNED_INSTANCE_ID:-}"

if [ -z "$INSTANCE_IDS" ]; then
    echo "✅ No running AWS instances."
    AWS_NOTHING=1
else
    AWS_NOTHING=0
fi

if [ "$AWS_NOTHING" = 0 ]; then
# By default, do NOT terminate the pinned instance (if set). In interactive mode, the user can opt-in via --ask-pinned.
TERMINATE_IDS="$INSTANCE_IDS"
PINNED_PRESENT=false
if [ -n "$PINNED_INSTANCE_ID" ]; then
    if echo " $INSTANCE_IDS " | grep -q " $PINNED_INSTANCE_ID "; then
        PINNED_PRESENT=true
        # Remove pinned from the default termination set
        TERMINATE_IDS=$(echo "$TERMINATE_IDS" | tr ' ' '\n' | grep -v "^${PINNED_INSTANCE_ID}$" | tr '\n' ' ' | xargs)
    fi
fi

# Count instances
INSTANCE_COUNT=$(echo "$INSTANCE_IDS" | wc -w)
TERMINATE_COUNT=0
if [ -n "$TERMINATE_IDS" ]; then
    TERMINATE_COUNT=$(echo "$TERMINATE_IDS" | wc -w)
fi

echo "Found $INSTANCE_COUNT running instance(s):"
echo "================================"

# Show details of each instance
aws ec2 describe-instances \
    --region "$REGION" \
    --instance-ids $INSTANCE_IDS \
    --query 'Reservations[*].Instances[*].[InstanceId,InstanceType,State.Name,PublicIpAddress,LaunchTime]' \
    --output table

echo ""
echo "Instance IDs: $INSTANCE_IDS"
if [ "$PINNED_PRESENT" = true ]; then
    echo "Pinned instance detected (AWS_PINNED_INSTANCE_ID): $PINNED_INSTANCE_ID"
    if [ "$FORCE" = true ]; then
        echo "⚠️  Force mode enabled; pinned instance will NOT be terminated."
    else
        echo "⚠️  Pinned instance will NOT be terminated unless you opt-in with --ask-pinned."
    fi
fi
echo ""

# Optional: ask whether to terminate the pinned instance too (interactive only).
if [ "$PINNED_PRESENT" = true ] && [ "$ASK_PINNED" = true ] && [ "$FORCE" = false ]; then
    read -p "Terminate pinned instance $PINNED_INSTANCE_ID too? (yes/N): " CONFIRM_PINNED
    if [ "$CONFIRM_PINNED" = "yes" ]; then
        if [ -n "$TERMINATE_IDS" ]; then
            TERMINATE_IDS="$TERMINATE_IDS $PINNED_INSTANCE_ID"
        else
            TERMINATE_IDS="$PINNED_INSTANCE_ID"
        fi
        TERMINATE_COUNT=$(echo "$TERMINATE_IDS" | wc -w)
    fi
fi

if [ -n "$TERMINATE_IDS" ]; then
# Ask for confirmation unless forced
if [ "$FORCE" = false ]; then
    read -p "⚠️  Terminate $TERMINATE_COUNT AWS instance(s)? (yes/N): " CONFIRM
    if [ "$CONFIRM" != "yes" ]; then
        echo "❌ Cancelled. No AWS instances terminated."
    else
        echo "⏳ Terminating AWS instances..."
        aws ec2 terminate-instances \
            --region "$REGION" \
            --instance-ids $TERMINATE_IDS \
            --query 'TerminatingInstances[*].[InstanceId,CurrentState.Name]' \
            --output table
        if [ "$WAIT" = true ]; then
            echo ""
            echo "⏳ Waiting for all instances to be fully terminated..."
            aws ec2 wait instance-terminated \
                --region "$REGION" \
                --instance-ids $TERMINATE_IDS
            echo "✅ All $TERMINATE_COUNT instance(s) fully terminated."
        else
            echo ""
            echo "✅ Termination initiated for $TERMINATE_COUNT instance(s)."
        fi
    fi
else
    echo "⏳ Terminating AWS instances..."
    aws ec2 terminate-instances \
        --region "$REGION" \
        --instance-ids $TERMINATE_IDS \
        --query 'TerminatingInstances[*].[InstanceId,CurrentState.Name]' \
        --output table
    if [ "$WAIT" = true ]; then
        echo ""
        echo "⏳ Waiting for all instances to be fully terminated..."
        aws ec2 wait instance-terminated \
            --region "$REGION" \
            --instance-ids $TERMINATE_IDS
        echo "✅ All $TERMINATE_COUNT instance(s) fully terminated."
    else
        echo ""
        echo "✅ Termination initiated for $TERMINATE_COUNT instance(s)."
    fi
fi
else
    echo "✅ Nothing to terminate (only pinned instance is running and it was kept)."
fi
fi

# End AWS provider block
fi

if [ "$PROVIDER_NAME" = "all" ] || [ "$PROVIDER_NAME" = "docker" ]; then
# --- Docker VMs (containers using happysixd/osworld-docker) ---
echo ""
echo "🐳 Checking Docker VMs (happysixd/osworld-docker)..."

# Determine how to run docker commands: locally if docker CLI is available,
# otherwise SSH to the Docker host (DOCKER_SSH_HOST or extracted from DOCKER_HOST).
_DOCKER_SSH_TARGET=""
if ! command -v docker &>/dev/null; then
    # docker CLI not installed locally — need to SSH to Docker host
    if [ -n "${DOCKER_SSH_HOST:-}" ]; then
        _DOCKER_SSH_TARGET="$DOCKER_SSH_HOST"
    elif [ -n "${DOCKER_HOST:-}" ]; then
        # Extract user@host from DOCKER_HOST=ssh://user@host
        _DOCKER_SSH_TARGET="${DOCKER_HOST#ssh://}"
        _DOCKER_SSH_TARGET="${_DOCKER_SSH_TARGET%%:*}"  # strip port if any
        _DOCKER_SSH_TARGET="${_DOCKER_SSH_TARGET%%/*}"  # strip path if any
    fi
    if [ -z "$_DOCKER_SSH_TARGET" ]; then
        echo "⚠️  docker CLI not installed and no DOCKER_SSH_HOST or DOCKER_HOST configured."
        echo "   Cannot check Docker VMs. Skipping."
    else
        echo "   (docker CLI not found locally, using SSH to $_DOCKER_SSH_TARGET)"
    fi
fi

_docker_cmd() {
    if [ -n "$_DOCKER_SSH_TARGET" ]; then
        # Properly quote each argument for remote shell
        local _cmd=""
        for _arg in "$@"; do
            _cmd+=" $(printf '%q' "$_arg")"
        done
        ssh -o ConnectTimeout=5 -o ServerAliveInterval=2 -o ServerAliveCountMax=2 -o BatchMode=yes "$_DOCKER_SSH_TARGET" "$_cmd"
    else
        # Timeout prevents hanging when DOCKER_HOST points to an unresponsive remote host
        timeout 5 "$@"
    fi
}

if command -v docker &>/dev/null || [ -n "$_DOCKER_SSH_TARGET" ]; then
    # Verify connectivity first (for SSH mode)
    if [ -n "$_DOCKER_SSH_TARGET" ]; then
        if ssh -o ConnectTimeout=5 -o ServerAliveInterval=2 -o ServerAliveCountMax=2 -o BatchMode=yes "$_DOCKER_SSH_TARGET" true 2>/dev/null; then
            _DOCKER_REACHABLE=true
        elif [ "$WAIT" = "true" ]; then
            # --wait: keep retrying until Docker host becomes reachable
            _DOCKER_MAX_RETRIES=30
            _DOCKER_RETRY_INTERVAL=10
            _DOCKER_ATTEMPT=0
            echo "⚠️  Cannot reach Docker host $_DOCKER_SSH_TARGET (SSH failed/timed out)."
            echo "   --wait: retrying every ${_DOCKER_RETRY_INTERVAL}s (up to ${_DOCKER_MAX_RETRIES} attempts)..."
            while [ "$_DOCKER_ATTEMPT" -lt "$_DOCKER_MAX_RETRIES" ]; do
                sleep "$_DOCKER_RETRY_INTERVAL"
                _DOCKER_ATTEMPT=$((_DOCKER_ATTEMPT + 1))
                if ssh -o ConnectTimeout=5 -o ServerAliveInterval=2 -o ServerAliveCountMax=2 -o BatchMode=yes "$_DOCKER_SSH_TARGET" true 2>/dev/null; then
                    _DOCKER_REACHABLE=true
                    echo "✅ Docker host $_DOCKER_SSH_TARGET is now reachable (attempt $_DOCKER_ATTEMPT)."
                    break
                fi
            done
            if [ "${_DOCKER_REACHABLE:-}" != "true" ]; then
                echo "❌ Docker host $_DOCKER_SSH_TARGET still unreachable after $_DOCKER_MAX_RETRIES attempts. Giving up."
            fi
        else
            echo "⚠️  Cannot reach Docker host $_DOCKER_SSH_TARGET (SSH failed/timed out)."
            echo "   Skipping Docker cleanup. Use --wait to retry until reachable."
        fi
    else
        _DOCKER_REACHABLE=true
    fi

    if [ "${_DOCKER_REACHABLE:-}" = "true" ]; then
        DOCKER_CONTAINERS=$(_docker_cmd docker ps -q -f "ancestor=happysixd/osworld-docker" 2>/dev/null || true)
        if [ -z "$DOCKER_CONTAINERS" ]; then
            echo "✅ No running Docker VMs found."
        else
            DOCKER_COUNT=$(echo "$DOCKER_CONTAINERS" | wc -w)
            echo "Found $DOCKER_COUNT running Docker VM(s)."
            if [ "$FORCE" = false ]; then
                read -p "⚠️  Stop and remove $DOCKER_COUNT Docker VM(s)? (yes/N): " CONFIRM_DOCKER
                if [ "$CONFIRM_DOCKER" != "yes" ]; then
                    echo "❌ Docker VMs left running."
                else
                    echo "⏳ Stopping and removing Docker VMs..."
                    _docker_cmd docker rm -f $DOCKER_CONTAINERS >/dev/null 2>&1
                    echo "✅ $DOCKER_COUNT Docker VM(s) removed."
                fi
            else
                echo "⏳ Stopping and removing Docker VMs..."
                _docker_cmd docker rm -f $DOCKER_CONTAINERS >/dev/null 2>&1
                echo "✅ $DOCKER_COUNT Docker VM(s) removed."
            fi
        fi
    fi
fi
fi

# --- Singularity / Apptainer VMs ---
# Common SSH options so an unresponsive remote host can't hang the whole script.
_SING_SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=3 -o ServerAliveCountMax=3)

_run_on_host() {
    local ssh_host="$1"
    shift
    if [ -n "$ssh_host" ]; then
        ssh "${_SING_SSH_OPTS[@]}" "$ssh_host" "$@"
    else
        "$@"
    fi
}

_run_host_script() {
    local ssh_host="$1"
    local script="$2"
    if [ -n "$ssh_host" ]; then
        ssh "${_SING_SSH_OPTS[@]}" "$ssh_host" "bash -lc $(printf '%q' "$script")"
    else
        bash -c "$script"
    fi
}

_sanitize_log_component() {
    printf '%s' "$1" | tr -c 'A-Za-z0-9_.-' '_' | cut -c1-80
}

_original_command_for_log() {
    local _arg
    printf '%q' "$0"
    for _arg in "${ORIGINAL_ARGS[@]+"${ORIGINAL_ARGS[@]}"}"; do
        printf ' %q' "$_arg"
    done
    printf '\n'
}

_pids_to_csv() {
    printf '%s\n' "$1" | awk 'NF { printf "%s%s", sep, $1; sep="," } END { print "" }'
}

_write_process_table_for_log() {
    local ssh_host="$1" pids="$2" pids_csv
    pids_csv="$(_pids_to_csv "$pids")"
    if [ -z "$pids_csv" ]; then
        echo "none"
        return 0
    fi

    if [ -n "$ssh_host" ]; then
        _run_host_script "$ssh_host" "ps -ww -o pid=,ppid=,pgid=,sid=,stat=,etime=,args= -p $(printf '%q' "$pids_csv") 2>/dev/null || true"
    else
        ps -ww -o pid=,ppid=,pgid=,sid=,stat=,etime=,args= -p "$pids_csv" 2>/dev/null || true
    fi
}

_write_session_ids_for_log() {
    local ssh_host="$1" pids="$2" p sid source
    if [ -n "$ssh_host" ]; then
        echo "remote session env capture skipped"
        return 0
    fi

    for p in $pids; do
        case "$p" in ""|*[!0-9]*) continue ;; esac
        sid=""
        source=""
        if [ -r "/proc/$p/environ" ]; then
            sid=$(tr '\0' '\n' < "/proc/$p/environ" 2>/dev/null | awk -F= '
                $1 == "RUN_SESSION_ID" { print $2 "\tRUN_SESSION_ID"; exit }
                $1 == "OSWORLD_RUN_SESSION_ID" { print $2 "\tOSWORLD_RUN_SESSION_ID"; exit }
            ' || true)
            source="${sid#*$'\t'}"
            sid="${sid%%$'\t'*}"
        fi
        if [ -n "$sid" ]; then
            echo "$p run_session_id=$sid source=$source"
        else
            echo "$p run_session_id=<unset-or-unreadable>"
        fi
    done
}

_begin_singularity_cleanup_log() {
    local host_label="$1" ssh_host="$2" pids="$3" count="$4" pids_oneline="$5"
    local log_dir log_host timestamp log_file
    log_dir="${TERMINATE_LOG_DIR:-${OSWORLD_TERMINATE_LOG_DIR:-$SCRIPT_DIR/logs/terminate_all_instances}}"
    mkdir -p "$log_dir" 2>/dev/null || return 0
    timestamp="$(date -u '+%Y%m%dT%H%M%SZ')"
    log_host="$(_sanitize_log_component "$host_label")"
    [ -n "$log_host" ] || log_host="host"
    log_file="$log_dir/${timestamp}_${log_host}_$$.log"

    {
        echo "=== terminate_all_instances Singularity cleanup ==="
        echo "timestamp_utc=$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
        echo "host=$host_label"
        echo "ssh_host=${ssh_host:-local}"
        echo "script_pid=$$"
        echo "cwd=$PWD"
        echo "command=$(_original_command_for_log)"
        echo "matched_count=$count"
        echo "matched_pids=$pids_oneline"
        echo "--- process table before kill ---"
        _write_process_table_for_log "$ssh_host" "$pids"
        echo "--- run session id by pid before kill ---"
        _write_session_ids_for_log "$ssh_host" "$pids"
    } >> "$log_file" 2>&1

    printf '%s\n' "$log_file"
}

_finish_singularity_cleanup_log() {
    local log_file="$1" ssh_host="$2" remaining remaining_count remaining_oneline
    [ -n "$log_file" ] || return 0
    remaining="$(_collect_singularity_vm_pids "$ssh_host")"
    if [ $? -ne 0 ]; then
        remaining_count="unknown (SSH check failed)"
        remaining_oneline=""
        remaining=""
    elif [ -n "$remaining" ]; then
        remaining_count=$(echo "$remaining" | wc -w)
        remaining_oneline=$(echo "$remaining" | tr '\n' ' ' | xargs)
    else
        remaining_count=0
        remaining_oneline=""
    fi
    {
        echo "--- remaining process table after kill ---"
        echo "remaining_count=$remaining_count"
        echo "remaining_pids=${remaining_oneline:-none}"
        if [ -n "$remaining" ]; then
            _write_process_table_for_log "$ssh_host" "$remaining"
            echo "--- run session id by remaining pid ---"
            _write_session_ids_for_log "$ssh_host" "$remaining"
        else
            echo "none"
        fi
        echo "finished_utc=$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    } >> "$log_file" 2>&1
}

# Kill Singularity VMs using PID files written by the provider (remote_run.sh).
# Instance dirs live at:
#   $SINGULARITY_LOCAL_OVERLAY_BASE/instance-*  (when the env var is set, e.g. /dev/shm/osworld-singularity/instance-*)
#   /tmp/osworld-singularity-instance-*          (legacy fallback when the env var is unset)
_kill_singularity_by_pidfiles() {
    local ssh_host="$1"
    local ovl_base="${SINGULARITY_LOCAL_OVERLAY_BASE:-/tmp/osworld-singularity}"
    _run_host_script "$ssh_host" "
        set +e
        for d in ${ovl_base}/instance-*/ /tmp/osworld-singularity-instance-*/; do
            [ -d \"\$d\" ] || continue
            [ -f \"\$d/pid\" ] || continue
            pid=\$(cat \"\$d/pid\" 2>/dev/null)
            [ -n \"\$pid\" ] || continue
            pgid=\$(ps -o pgid= -p \"\$pid\" 2>/dev/null | tr -d ' ')
            [ -n \"\$pgid\" ] && kill -9 -\"\$pgid\" 2>/dev/null || true
            rm -rf \"\$d\"
        done
    " 2>/dev/null || true
}

_collect_singularity_vm_pids() {
    local ssh_host="$1"
    # Write the detection script to a temp file so pgrep patterns don't appear
    # in the bash process's command line (which would cause false positives).
    # Patterns use "(^|/)" instead of "^" so processes launched with a full
    # path (e.g. "/usr/bin/qemu-system-x86_64 ...") still match — an anchor
    # of "^qemu-system" only matches when argv[0] is the bare command name.
    local _tmpscript
    _tmpscript=$(mktemp /tmp/_osworld_collect_pids.XXXXXX.sh)
    cat > "$_tmpscript" << 'DETECT_EOF'
#!/bin/bash
{
    pgrep -u "$(id -un)" -f "(^|/)Apptainer runtime parent:" 2>/dev/null || true
    pgrep -u "$(id -un)" -f "(^|/)apptainer .* run([[:space:]]|$)" 2>/dev/null || true
    pgrep -u "$(id -un)" -f "(^|/)singularity .* run([[:space:]]|$)" 2>/dev/null || true
    pgrep -u "$(id -un)" -f "(^|/)qemu-system(-x86_64)?([[:space:]]|$)" 2>/dev/null || true
    pgrep -u "$(id -un)" -f "(^|/)nginx: master process nginx -e stderr$" 2>/dev/null || true
    pgrep -u "$(id -un)" -f "(^|/)nginx: worker process$" 2>/dev/null || true
    pgrep -u "$(id -un)" -f "squashfuse" 2>/dev/null || true
    pgrep -u "$(id -un)" -f "fuse-overlay" 2>/dev/null || true
} | awk "NF" | sort -u
DETECT_EOF
    chmod +x "$_tmpscript"

    # SSH to a busy VM host (e.g. one running dozens of VMs) can transiently
    # fail (sshd MaxStartups throttling, brief network blip) even though the
    # host and its VMs are fine. "|| true" here would make a failed check
    # indistinguishable from a confirmed-empty result, so callers would wrongly
    # report "No Singularity VMs" and skip real cleanup. Retry once, then
    # surface the failure via a non-zero return instead of hiding it.
    local _out _rc _attempt
    for _attempt in 1 2; do
        if [ -n "$ssh_host" ]; then
            _out=$(ssh "${_SING_SSH_OPTS[@]}" "$ssh_host" "bash -s" <"$_tmpscript" 2>/dev/null)
            _rc=$?
        else
            _out=$(bash "$_tmpscript" 2>/dev/null)
            _rc=$?
        fi
        if [ -z "$ssh_host" ] || [ "$_rc" -eq 0 ]; then
            break
        fi
        [ "$_attempt" -eq 1 ] && sleep 2
    done
    rm -f "$_tmpscript"

    if [ -n "$ssh_host" ] && [ "$_rc" -ne 0 ]; then
        return 1
    fi
    printf '%s\n' "$_out"
}

# Remove runtime Singularity storage/overlay/override dirs that live next to the
# VM image (e.g. docker_vm_data/.singularity-*) and, when possible, workspace-
# level state files. Safe to call even if the directories don't exist.
_cleanup_singularity_dirs_for_host() {
    local ssh_host="$1"
    # Local VM image dir (Python SingularityProvider): docker_vm_data next to this script.
    local local_vm_root="${SCRIPT_DIR}/docker_vm_data"
    # Remote VM image dir (simple_singularity_ssh over SSH): SINGULARITY_SSH_REPO on the remote host,
    # defaulting to this repo's path (shared filesystem).
    local remote_vm_root="${SINGULARITY_SSH_REPO:-$SCRIPT_DIR}"

    if [ -z "$ssh_host" ]; then
        # Local host: keep the .singularity-* directory structure, but clear
        # their contents (remove instance-* subdirs, overlay files, etc.).
        # Fire-and-forget: rm -rf in the background so we don't block on
        # multi-GB overlay deletes (especially slow on NFS).
        _clear_dir_contents() {
            local d="$1"
            [ -n "$d" ] || return 0
            if [ ! -d "$d" ]; then
                mkdir -p "$d" 2>/dev/null || return 0
                return 0
            fi
            ( rm -rf \
                "${d%/}/"* \
                "${d%/}/".[!.]* \
                "${d%/}/"..?* \
                >/dev/null 2>&1 & ) 2>/dev/null || true
        }

        if [ -d "$local_vm_root" ]; then
            _clear_dir_contents "$local_vm_root/.singularity-storage"
            _clear_dir_contents "$local_vm_root/.singularity-overlays"
            _clear_dir_contents "$local_vm_root/.singularity-overlay"
            _clear_dir_contents "$local_vm_root/.singularity-overrides"
        fi

        _clear_dir_contents "$SCRIPT_DIR/.singularity-storage"
        _clear_dir_contents "$SCRIPT_DIR/.singularity-overlays"
        _clear_dir_contents "$SCRIPT_DIR/.singularity-overlay"
        _clear_dir_contents "$SCRIPT_DIR/.singularity-overrides"

        # Clear local-disk overlay/storage dirs.
        # Honor SINGULARITY_LOCAL_OVERLAY_BASE (set in .env); fall back to the
        # code default /tmp/osworld-singularity.
        _LOCAL_OVL_BASE="${SINGULARITY_LOCAL_OVERLAY_BASE:-/tmp/osworld-singularity}"
        _clear_dir_contents "$_LOCAL_OVL_BASE/storage"
        _clear_dir_contents "$_LOCAL_OVL_BASE/overlays"
        # Also clean the default path in case it differs from the env override
        # (previous runs may have used the old default).
        if [ "$_LOCAL_OVL_BASE" != "/tmp/osworld-singularity" ]; then
            _clear_dir_contents "/tmp/osworld-singularity/storage"
            _clear_dir_contents "/tmp/osworld-singularity/overlays"
        fi

        # Clear local port reservation state file so stale reservations don't
        # accumulate across runs and exhaust the port space.
        rm -f "/tmp/singularity_ports_state_$(id -u).json" "/tmp/singularity_port_allocation_$(id -u).lck" 2>/dev/null || true
    else
        # Remote host: if we know the repo path there (SINGULARITY_SSH_REPO),
        # keep the .singularity-* dir structure but clear their contents.
        if [ -n "$remote_vm_root" ]; then
            # Fire-and-forget on the remote host: nohup + setsid + & so the
            # rm -rf survives the ssh session closing. We do NOT wait for it.
            # On busy hosts (e.g. gpub-4 with 30 stale instances) the
            # synchronous version was hanging the script for minutes.
            _run_host_script "$ssh_host" "
                vm_root=\"${remote_vm_root%/}\"
                _bg_clear() {
                  d=\"\$1\"
                  [ -n \"\$d\" ] || return 0
                  if [ ! -d \"\$d\" ]; then
                    mkdir -p \"\$d\" 2>/dev/null || return 0
                    return 0
                  fi
                  setsid nohup rm -rf \
                    \"\${d%/}/\"* \
                    \"\${d%/}/\".[!.]* \
                    \"\${d%/}/\"..?* \
                    >/dev/null 2>&1 < /dev/null &
                  disown 2>/dev/null || true
                }
                if [ -d \"\$vm_root/docker_vm_data\" ]; then
                  root=\"\$vm_root/docker_vm_data\"
                  _bg_clear \"\$root/.singularity-storage\"
                  _bg_clear \"\$root/.singularity-overlays\"
                  _bg_clear \"\$root/.singularity-overlay\"
                  _bg_clear \"\$root/.singularity-overrides\"
                fi
                _bg_clear \"\$vm_root/.singularity-storage\"
                _bg_clear \"\$vm_root/.singularity-overlays\"
                _bg_clear \"\$vm_root/.singularity-overlay\"
                _bg_clear \"\$vm_root/.singularity-overrides\"
                # Clean the remote overlay base (e.g. /dev/shm/osworld-singularity).
                # For remote VMs, instance dirs live directly under this base.
                _remote_ovl_base=\"${SINGULARITY_LOCAL_OVERLAY_BASE:-/tmp/osworld-singularity}\"
                if [ -d \"\$_remote_ovl_base\" ]; then
                    _bg_clear \"\$_remote_ovl_base\"
                fi
                if [ \"\$_remote_ovl_base\" != \"/tmp/osworld-singularity\" ] && [ -d \"/tmp/osworld-singularity\" ]; then
                    _bg_clear \"/tmp/osworld-singularity\"
                fi
                # Return immediately; do not wait on background rm jobs.
                exit 0
            " 2>/dev/null || true
        fi
        # Clear remote port state files (host-keyed and legacy) when cleaning a remote Singularity server.
        rm -f \
            "$SCRIPT_DIR"/.singularity_ports_state_remote*.json \
            "$SCRIPT_DIR"/.singularity_port_allocation_remote*.lck \
            2>/dev/null || true
    fi
}

_terminate_singularity_host() {
    local host_label="$1"  # "local" or hostname
    local ssh_host="$2"    # "" for local, hostname for remote

    # For remote hosts, verify command execution first. Without this check, an
    # SSH failure can be misreported as "no VMs".
    if [ -n "$ssh_host" ]; then
        if ! _run_on_host "$ssh_host" true >/dev/null 2>&1; then
            echo "⚠️  Cannot execute remote cleanup command on $host_label (SSH failed)."
            echo "    Skipping remote Singularity cleanup for this host."
            return 1
        fi
    fi

    # First terminate by PID file (provider writes .../pid per instance); removes instance dirs too.
    _kill_singularity_by_pidfiles "$ssh_host"

    local pids
    pids=$(_collect_singularity_vm_pids "$ssh_host")
    if [ $? -ne 0 ]; then
        echo "⚠️  Could not verify Singularity VM state on $host_label (SSH check failed after retry)."
        echo "    NOT reporting as clean — re-run cleanup for this host to be sure."
        return 1
    fi

    if [ -z "$pids" ]; then
        echo "✅ No Singularity VMs on $host_label."
        # Still remove any leftover runtime dirs/state (e.g., docker_vm_data/.singularity-*)
        # so the next run starts clean even if the previous run crashed.
        _cleanup_singularity_dirs_for_host "$ssh_host"
        return
    fi

    local count
    count=$(echo "$pids" | wc -w)
    echo "Found $count Singularity VM-related process(es) on $host_label."
    local pids_oneline cleanup_log_file
    pids_oneline=$(echo "$pids" | tr '\n' ' ' | xargs)
    cleanup_log_file="$(_begin_singularity_cleanup_log "$host_label" "$ssh_host" "$pids" "$count" "$pids_oneline")"
    if [ -n "$cleanup_log_file" ]; then
        echo "📝 Singularity cleanup log: $cleanup_log_file"
    fi

    if [ "$FORCE" = false ]; then
        read -p "⚠️  Kill $count Singularity VM-related process(es) on $host_label? (yes/N): " CONFIRM_SING
        if [ "$CONFIRM_SING" != "yes" ]; then
            echo "❌ Singularity VM-related processes on $host_label left running."
            return
        fi
    fi

    echo "⏳ Killing Singularity VM-related processes on $host_label..."
    # Write kill script to temp file so pgrep patterns don't appear in bash's cmdline
    # (avoids false positives where the kill script matches its own process).
    local _killscript
    _killscript=$(mktemp /tmp/_osworld_kill_pids.XXXXXX.sh)
    cat > "$_killscript" << KILL_EOF
#!/bin/bash
set +e
# Kill all at once with SIGKILL (no need for graceful shutdown on VM processes)
for p in $pids_oneline; do kill -9 "\$p" 2>/dev/null || true; done
# Quick poll: verify processes are gone (up to 5s)
for i in \$(seq 1 5); do
  vm_pids=\$({
    pgrep -u "\$(id -un)" -f "(^|/)Apptainer runtime parent:" 2>/dev/null || true
    pgrep -u "\$(id -un)" -f "(^|/)apptainer .* run([[:space:]]|\$)" 2>/dev/null || true
    pgrep -u "\$(id -un)" -f "(^|/)singularity .* run([[:space:]]|\$)" 2>/dev/null || true
    pgrep -u "\$(id -un)" -f "(^|/)qemu-system(-x86_64)?([[:space:]]|\$)" 2>/dev/null || true
    pgrep -u "\$(id -un)" -f "(^|/)nginx: master process nginx -e stderr\$" 2>/dev/null || true
    pgrep -u "\$(id -un)" -f "(^|/)nginx: worker process\$" 2>/dev/null || true
    pgrep -u "\$(id -un)" -f "squashfuse" 2>/dev/null || true
    pgrep -u "\$(id -un)" -f "fuse-overlay" 2>/dev/null || true
  } | awk "NF" | sort -u)
  if [ -z "\$vm_pids" ]; then
    echo "✅ Singularity processes cleared after \${i}s."
    exit 0
  fi
  # Re-kill any survivors
  for p in \$vm_pids; do kill -9 "\$p" 2>/dev/null || true; done
  sleep 1
done
echo "⚠️  Some Singularity processes still alive after 5s:"
ps -o pid=,args= -p \$vm_pids 2>/dev/null || true
KILL_EOF
    chmod +x "$_killscript"
    if [ -n "$ssh_host" ]; then
        ssh "${_SING_SSH_OPTS[@]}" "$ssh_host" "bash -s" <"$_killscript" 2>/dev/null || true
    else
        bash "$_killscript" 2>/dev/null || true
    fi
    rm -f "$_killscript"
    _finish_singularity_cleanup_log "$cleanup_log_file" "$ssh_host"

    echo "✅ $count Singularity VM-related process(es) terminated on $host_label."

    # Clean up PID files
    local pid_file
    pid_file="${SCRIPT_DIR}/.singularity_osworld.pid"
    [ -f "$pid_file" ] && rm -f "$pid_file"

    # Best-effort: remove any leftover Singularity runtime dirs (.singularity-storage,
    # .singularity-overlays, .singularity-overrides, and port state files) so a fresh
    # run starts from a clean slate. Multi-GB GT-Rollout qcow2 overlays + slow
    # fuse-overlayfs detach can make this take minutes; run it in the background
    # so Ctrl+C returns promptly. Detach stdio so the script doesn't wait on it.
    _cleanup_singularity_dirs_for_host "$ssh_host" </dev/null >/dev/null 2>&1 &
    disown 2>/dev/null || true
}

if [ "$PROVIDER_NAME" = "all" ] || [ "$PROVIDER_NAME" = "singularity" ]; then

# --singularity_server overrides env: local = this machine only; any hostname = that host only
if [ -n "$SINGULARITY_HOST" ]; then
    ONLY_HOST="$SINGULARITY_HOST"
else
    ONLY_HOST="${SINGULARITY_ONLY_HOST:-}"
fi
SKIP_SINGULARITY_CLEANUP=false
if [ -n "$ONLY_HOST" ] && _is_provider_label_not_singularity_host "$ONLY_HOST"; then
    echo "⚠️  $ONLY_HOST is a provider label, not a Singularity host."
    echo "    Skipping Singularity cleanup for this label. Use --provider_name $ONLY_HOST for provider cleanup."
    SKIP_SINGULARITY_CLEANUP=true
else
    # When targeting a specific remote host, use it as SSH host for cleanup.
    # If user passed --singularity_server <host>, prefer that over env SINGULARITY_SSH_HOST.
    if [ -n "$ONLY_HOST" ] && [ "$ONLY_HOST" != "local" ]; then
        if [ -n "$SINGULARITY_HOST" ]; then
            SINGULARITY_SSH_HOST="$ONLY_HOST"
        else
            SINGULARITY_SSH_HOST="${SINGULARITY_SSH_HOST:-$ONLY_HOST}"
        fi
    fi
fi

# Local host cleanup (skipped when ONLY_HOST is a specific remote)
if [ "$SKIP_SINGULARITY_CLEANUP" != true ] && { [ -z "$ONLY_HOST" ] || [ "$ONLY_HOST" = "local" ]; }; then
    echo ""
    echo "📦 Checking Singularity/Apptainer VMs (happysixd/osworld-docker)..."
    _terminate_singularity_host "local" ""
fi

SINGULARITY_SSH_HOST="${SINGULARITY_SSH_HOST:-}"
# Remote host cleanup (when ONLY_HOST is unset or matches this SSH host)
if [ "$SKIP_SINGULARITY_CLEANUP" != true ] && [ -n "$SINGULARITY_SSH_HOST" ]; then
    if [ -z "$ONLY_HOST" ] || [ "$ONLY_HOST" = "$SINGULARITY_SSH_HOST" ]; then
        echo ""
        echo "📦 Checking Singularity VMs on remote host: $SINGULARITY_SSH_HOST..."
        _terminate_singularity_host "$SINGULARITY_SSH_HOST" "$SINGULARITY_SSH_HOST"
    fi
fi
fi
