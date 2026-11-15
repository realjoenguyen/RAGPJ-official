#!/usr/bin/env bash
set -euo pipefail

POLICY_PORT=8000
POLICY_REMOTE_PORT=""
GROUND_PORT=8001
GROUND_REMOTE_PORT=""
POLICY_HOST=""
GROUND_HOST=""
DRY_RUN=0

TUNNEL_BIN="ssh"
TUNNEL_PREFIX_ARGS=(-f -N)

usage() {
    cat <<'USAGE'
Usage: GTA1_tunnels_local_ssh.sh [options]

Open supervised local SSH tunnels to policy and/or grounding servers.

Examples:
  scripts/bash/GTA1_tunnels_local_ssh.sh --policy gpuh-4 --ground gpuh4
  scripts/bash/GTA1_tunnels_local_ssh.sh --policy gpuh-4:8002 --ground gpuh-4
  scripts/bash/GTA1_tunnels_local_ssh.sh --policy gpuh-4:8003:8002
  scripts/bash/GTA1_tunnels_local_ssh.sh --policy nvidia/gpu06:8000:28000

HOST may be LOGIN/NODE: ssh to LOGIN and forward to NODE (a Slurm compute
node that refuses direct ssh) instead of the login node's localhost.

Options:
  --policy HOST[:PORT]                SSH host for policy server. Defaults to port 8000.
  --policy HOST:LOCAL_PORT:REMOTE_PORT
                                      Map local policy port to fixed remote port.
  --ground HOST[:PORT]                SSH host for grounding server. Defaults to port 8001.
  --ground HOST:LOCAL_PORT:REMOTE_PORT
                                      Map local grounding port to fixed remote port.
  --grounding HOST                    Alias for --ground.
  --policy-port PORT                  Override policy local port.
  --policy-remote-port PORT           Override policy remote port.
  --ground-port PORT                  Override grounding local port.
  --grounding-port PORT               Alias for --ground-port.
  --ground-remote-port PORT           Override grounding remote port.
  --grounding-remote-port PORT        Alias for --ground-remote-port.
  --dry-run                           Print tunnel commands without running them.
  -h, --help                          Show this help.

Uses plain ssh -f -N (no auto-reconnect on link drop).
Set OSWORLD_TUNNEL_REPLACE_EXISTING=1 to replace SSH tunnels that bind the
requested local port to a different host.
USAGE
}

die() {
    echo "Error: $*" >&2
    echo >&2
    usage >&2
    exit 2
}

require_value() {
    local flag="$1"
    local value="${2:-}"
    if [ -z "$value" ] || [[ "$value" == --* ]]; then
        die "$flag requires a value"
    fi
}

validate_port() {
    local name="$1"
    local port="$2"
    if ! [[ "$port" =~ ^[0-9]+$ ]] || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
        die "$name must be an integer from 1 to 65535"
    fi
}

split_host_port_arg() {
    local flag="$1"
    local spec="$2"
    local host_var="$3"
    local port_var="$4"
    local remote_port_var="$5"
    local host="$spec"
    local port=""
    local remote_port=""
    local rest=""

    if [[ "$spec" == *:* ]]; then
        host="${spec%%:*}"
        rest="${spec#*:}"
        if [[ "$rest" == *:* ]]; then
            port="${rest%%:*}"
            remote_port="${rest#*:}"
            if [[ "$remote_port" == *:* ]]; then
                die "$flag expects HOST, HOST:PORT, or HOST:LOCAL_PORT:REMOTE_PORT"
            fi
        else
            port="$rest"
        fi
        if [ -z "$host" ] || [ -z "$port" ] || { [[ "$rest" == *:* ]] && [ -z "$remote_port" ]; }; then
            die "$flag expects HOST, HOST:PORT, or HOST:LOCAL_PORT:REMOTE_PORT"
        fi
        validate_port "$flag port" "$port"
        if [ -n "$remote_port" ]; then
            validate_port "$flag remote port" "$remote_port"
        fi
    fi

    printf -v "$host_var" '%s' "$host"
    if [ -n "$port" ]; then
        printf -v "$port_var" '%s' "$port"
    fi
    if [ -n "$remote_port" ]; then
        printf -v "$remote_port_var" '%s' "$remote_port"
    fi
}

normalize_host() {
    local host="$1" node=""
    if [[ "$host" == */* ]]; then
        node="/${host#*/}"
        host="${host%%/*}"
    fi
    host="${host##*@}"
    host="${host%%:*}"
    host="${host%%.*}"
    printf '%s%s' "$host" "$node"
}

host_is_local() {
    local host candidate
    host="$(normalize_host "$1")"
    host="$(printf '%s' "$host" | tr '[:upper:]' '[:lower:]')"
    case "$host" in
        local|localhost|127|0)
            return 0
            ;;
    esac
    for candidate in "$(hostname -s 2>/dev/null || true)" "$(hostname -f 2>/dev/null || true)" "$(hostname 2>/dev/null || true)"; do
        candidate="$(normalize_host "$candidate")"
        candidate="$(printf '%s' "$candidate" | tr '[:upper:]' '[:lower:]')"
        if [ -n "$candidate" ] && [ "$host" = "$candidate" ]; then
            return 0
        fi
    done
    return 1
}

port_is_bound() {
    local port="$1"
    if command -v ss >/dev/null 2>&1 && ss -tln 2>/dev/null | grep -qE ":${port}[[:space:]]"; then
        return 0
    fi
    if command -v lsof >/dev/null 2>&1 && [ -n "$(lsof -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)" ]; then
        return 0
    fi
    if command -v netstat >/dev/null 2>&1 && netstat -tln 2>/dev/null | grep -qE ":${port}[[:space:]]"; then
        return 0
    fi
    return 1
}

find_ssh_tunnels_for_port() {
    local port="$1"
    local line pid args remote token forward remote_port target

    ps -u "$(id -u)" -o pid=,args= 2>/dev/null | while IFS= read -r line; do
        line="${line#"${line%%[![:space:]]*}"}"
        [ -n "$line" ] || continue
        pid="${line%%[[:space:]]*}"
        args="${line#"$pid"}"
        args="${args#"${args%%[![:space:]]*}"}"

        [[ "$args" == *ssh* ]] || continue

        set -- $args
        remote="${!#}"
        [ -n "$remote" ] || continue
        while [ "$#" -gt 0 ]; do
            forward=""
            case "$1" in
                -L)
                    shift
                    forward="${1:-}"
                    ;;
                -L*)
                    forward="${1#-L}"
                    ;;
            esac
            if [[ "$forward" == "${port}:"*:* ]]; then
                remote_port="${forward##*:}"
                target="${forward#*:}"
                target="${target%:*}"
                [ "$target" = "localhost" ] || remote="${remote}/${target}"
                printf '%s\t%s\t%s\t%s\n' "$pid" "$remote" "$remote_port" "$args"
                break
            fi
            shift
        done
    done
}

find_listeners_for_port() {
    local port="$1"
    local line pid command

    command -v lsof >/dev/null 2>&1 || return 0
    { lsof -nP -iTCP:"$port" -sTCP:LISTEN -FpFc 2>/dev/null || true; } | while IFS= read -r line; do
        case "$line" in
            p*)
                pid="${line#p}"
                command=""
                ;;
            c*)
                command="${line#c}"
                if [ -n "${pid:-}" ]; then
                    printf '%s\t%s\n' "$pid" "$command"
                fi
                ;;
        esac
    done
}

join_by_comma() {
    local IFS=", "
    printf '%s' "$*"
}

array_contains() {
    local needle="$1"
    shift
    local item
    for item in "$@"; do
        [ "$item" = "$needle" ] && return 0
    done
    return 1
}

ensure_port_available_for_host() {
    local port="$1"
    local host="$2"
    local remote_port="$3"
    local requested_host existing_tunnels listener_processes line pid existing_host existing_host_norm existing_remote_port
    local listener_command listener_command_lower
    local matched_host=0
    local -a stale_pids=()
    local -a stale_hosts=()
    local -a non_ssh_listeners=()

    port_is_bound "$port" || return 0

    requested_host="$(normalize_host "$host")"
    existing_tunnels="$(find_ssh_tunnels_for_port "$port")"
    while IFS=$'\t' read -r pid existing_host existing_remote_port _; do
        [ -n "$pid" ] || continue
        existing_host_norm="$(normalize_host "$existing_host")"
        if [ "$existing_host_norm" = "$requested_host" ] && [ "$existing_remote_port" = "$remote_port" ]; then
            matched_host=1
        else
            stale_pids+=("$pid")
            stale_hosts+=("${existing_host_norm}:${existing_remote_port:-unknown}")
        fi
    done <<< "$existing_tunnels"

    listener_processes="$(find_listeners_for_port "$port")"
    while IFS=$'\t' read -r pid listener_command; do
        [ -n "$pid" ] || continue
        array_contains "$pid" "${stale_pids[@]}" && continue
        listener_command_lower="$(printf '%s' "$listener_command" | tr '[:upper:]' '[:lower:]')"
        case "$listener_command_lower" in
            ssh|autossh)
                stale_pids+=("$pid")
                stale_hosts+=("unknown-ssh-listener")
                ;;
            *)
                non_ssh_listeners+=("${listener_command:-unknown}(pid=${pid})")
                ;;
        esac
    done <<< "$listener_processes"

    if [ "$matched_host" -eq 1 ]; then
        echo "ℹ️  port ${port} already bound by SSH tunnel to ${host}:${remote_port} — skipping" >&2
        return 0
    fi

    if [ ${#stale_pids[@]} -eq 0 ]; then
        if [ ${#non_ssh_listeners[@]} -gt 0 ]; then
            die "port ${port} is already bound locally by $(join_by_comma "${non_ssh_listeners[@]}"); cannot open tunnel to ${host}. Stop the local listener on port ${port} first."
        fi
        die "port ${port} is already bound locally, but no SSH tunnel for that port was found; cannot open tunnel to ${host}. Stop the local listener on port ${port} first."
    fi

    if [ "${OSWORLD_TUNNEL_REPLACE_EXISTING:-0}" = "0" ]; then
        die "port ${port} is already bound by SSH tunnel to $(join_by_comma "${stale_hosts[@]}"); requested tunnel is ${host}:${remote_port}."
    fi

    echo "♻️  port ${port} already bound by SSH tunnel to $(join_by_comma "${stale_hosts[@]}"); replacing with tunnel to ${host}:${remote_port}" >&2
    for pid in "${stale_pids[@]}"; do
        kill "$pid" 2>/dev/null || true
    done

    local _i
    for _i in 1 2 3 4 5; do
        port_is_bound "$port" || return 0
        sleep 1
    done

    die "port ${port} is still bound after stopping stale SSH tunnel(s); cannot open tunnel to ${host}."
}

run_tunnel() {
    local port="$1"
    local host="$2"
    local remote_port="$3"
    local ssh_host="${host%%/*}" target="localhost"
    [[ "$host" == */* ]] && target="${host#*/}"

    if host_is_local "$host" && [ "$port" = "$remote_port" ]; then
        echo "ℹ️  ${host}:${port} is local; no SSH tunnel needed" >&2
        return
    fi

    if [ "$DRY_RUN" -eq 1 ]; then
        echo "${TUNNEL_BIN} ${TUNNEL_PREFIX_ARGS[*]} -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ControlMaster=no -o ControlPath=none -L ${port}:${target}:${remote_port} ${ssh_host}"
        return
    fi

    # Batches on one host that wait on the same servers open the same tunnel at
    # the same moment: both saw the port free and the second ssh died on bind.
    # Check and bind under one lock per local port; ssh -f returns once its
    # listener is up, and 9>&- keeps the backgrounded ssh from holding the lock.
    (
        command -v flock >/dev/null 2>&1 && flock 9
        ensure_port_available_for_host "$port" "$host" "$remote_port"
        port_is_bound "$port" && exit 0
        # One fd per proxied connection: 70 envs x 9 WebDreamer sims passed
        # the default 1024, ssh stopped accepting and requests timed out.
        ulimit -n "$(ulimit -Hn)" 2>/dev/null || true
        "$TUNNEL_BIN" "${TUNNEL_PREFIX_ARGS[@]}" \
            -o ExitOnForwardFailure=yes \
            -o ServerAliveInterval=30 \
            -o ServerAliveCountMax=3 \
            -o ControlMaster=no \
            -o ControlPath=none \
            -L "${port}:${target}:${remote_port}" \
            "$ssh_host" 9>&-
    ) 9>"${TMPDIR:-/tmp}/gta1_tunnel_$(id -u)_${port}.lock"
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --policy)
            require_value "$1" "${2:-}"
            split_host_port_arg "$1" "$2" POLICY_HOST POLICY_PORT POLICY_REMOTE_PORT
            shift 2
            ;;
        --ground|--grounding)
            require_value "$1" "${2:-}"
            split_host_port_arg "$1" "$2" GROUND_HOST GROUND_PORT GROUND_REMOTE_PORT
            shift 2
            ;;
        --policy-port)
            require_value "$1" "${2:-}"
            POLICY_PORT="$2"
            shift 2
            ;;
        --policy-remote-port)
            require_value "$1" "${2:-}"
            POLICY_REMOTE_PORT="$2"
            shift 2
            ;;
        --ground-port|--grounding-port)
            require_value "$1" "${2:-}"
            GROUND_PORT="$2"
            shift 2
            ;;
        --ground-remote-port|--grounding-remote-port)
            require_value "$1" "${2:-}"
            GROUND_REMOTE_PORT="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "unknown option: $1"
            ;;
    esac
done

validate_port "--policy-port" "$POLICY_PORT"
POLICY_REMOTE_PORT="${POLICY_REMOTE_PORT:-$POLICY_PORT}"
validate_port "--policy-remote-port" "$POLICY_REMOTE_PORT"
validate_port "--ground-port" "$GROUND_PORT"
GROUND_REMOTE_PORT="${GROUND_REMOTE_PORT:-$GROUND_PORT}"
validate_port "--ground-remote-port" "$GROUND_REMOTE_PORT"

if [ -z "$POLICY_HOST" ] && [ -z "$GROUND_HOST" ]; then
    die "provide --policy and/or --ground"
fi

if [ -n "$POLICY_HOST" ]; then
    run_tunnel "$POLICY_PORT" "$POLICY_HOST" "$POLICY_REMOTE_PORT"
fi

if [ -n "$GROUND_HOST" ]; then
    run_tunnel "$GROUND_PORT" "$GROUND_HOST" "$GROUND_REMOTE_PORT"
fi
