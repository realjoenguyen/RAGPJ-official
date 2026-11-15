"""
Remote SSH utilities for the Singularity provider: killing instances, port
checking, SSH readiness probes, and KVM detection (with caching).
"""

import json
import logging
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Optional

from filelock import FileLock

try:
    from filelock import Timeout as FileLockTimeout
except ImportError:
    from filelock._error import Timeout as FileLockTimeout

from desktop_env.providers.singularity.constants import (
    REMOTE_KVM_CACHE_LOCK_TIMEOUT_SEC,
    REMOTE_KVM_CACHE_TTL_SEC,
    REMOTE_KVM_CHECK_RETRIES,
    REMOTE_KVM_CHECK_RETRY_DELAY_SEC,
    REMOTE_KVM_CHECK_TIMEOUT_SEC,
    REMOTE_SSH_CONNECT_TIMEOUT_SEC,
    REMOTE_SSH_LOG_EVERY,
    REMOTE_SSH_RETRY_DELAY_SEC,
    REMOTE_SSH_WAIT_TIMEOUT_SEC,
    _sanitize_host_key,
    _workspace_state_dir,
)

logger = logging.getLogger("desktopenv.providers.singularity.SingularityProvider")


def _kill_remote_singularity_instance(
    ssh_host: str,
    remote_instance_base: str,
    server_port: Optional[int] = None,
) -> None:
    """Kill the Singularity process tree for one instance on the remote host.

    Uses a PID file written by remote_run.sh, then kills the validated launcher
    session before falling back to process-group, instance-path, and port kills.
    Apptainer puts squashfuse/fuse-overlayfs in separate process groups, but they
    retain the launcher's session id after reparenting to init; a process-group
    kill alone therefore leaks those helpers after qemu exits.
    """
    base = remote_instance_base.rstrip("/")
    pidfile = f"{base}/pid"
    pidfile_quoted = shlex.quote(pidfile)
    path_quoted = shlex.quote(base)
    instance_id = ""
    if "-instance-" in remote_instance_base:
        instance_id = remote_instance_base.split("-instance-")[-1].rstrip("/")
    id_quoted = shlex.quote(instance_id) if instance_id else path_quoted
    audit_path = os.environ.get("OSWORLD_QEMU_KILL_AUDIT", "").strip()
    if not audit_path:
        audit_path = f"{base}/qemu_kill_audit.jsonl"
    audit_definition = (
        "_audit_signal() { "
        f"audit_path={shlex.quote(audit_path)}; "
        '[ -n "$audit_path" ] || return 0; '
        'audit_sig="$1"; audit_role="$2"; audit_pid="$3"; '
        'audit_sid="$4"; audit_pgid="$5"; audit_caller="$6"; '
        'audit_ts=$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ 2>/dev/null || date -u +%Y-%m-%dT%H:%M:%SZ); '
        'audit_starttime=$(awk "{print \\$22}" "/proc/$audit_pid/stat" 2>/dev/null || true); '
        'audit_host=$(hostname 2>/dev/null || printf unknown); '
        'audit_artifact="$base"; '
        "audit_escape() { printf \"%s\" \"$1\" | tr '\\r\\n\\\"' '___'; }; "
        'audit_caller=$(audit_escape "$audit_caller"); '
        'audit_role=$(audit_escape "$audit_role"); '
        'audit_host=$(audit_escape "$audit_host"); '
        'audit_artifact=$(audit_escape "$audit_artifact"); '
        'audit_line=$(printf "{\\"timestamp\\":\\"%s\\",\\"caller\\":\\"%s\\",\\"role\\":\\"%s\\",\\"pid\\":%s,\\"starttime\\":\\"%s\\",\\"sid\\":%s,\\"pgid\\":%s,\\"signal\\":\\"%s\\",\\"host\\":\\"%s\\",\\"artifact\\":\\"%s\\"}\\n" '
        '"$audit_ts" "$audit_caller" "$audit_role" "$audit_pid" '
        '"$audit_starttime" "${audit_sid:-null}" "${audit_pgid:-null}" '
        '"$audit_sig" "$audit_host" "$audit_artifact"); '
        '(timeout 1 sh -c \'printf "%s\\n" "$1" >> "$2"\' _ "$audit_line" "$audit_path" >/dev/null 2>&1 || true) & '
        "}; "
    )

    def run_remote(script: str, timeout_sec: int = 25) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_host, "bash", "-s"],
            input=script,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )

    # 1) PID file + validated launcher session (qemu and detached FUSE helpers)
    # 2) PID file process group fallback
    # 3) pkill by full instance path and instance id
    # 4) If server_port set: kill process holding that port
    port_kill = ""
    if server_port is not None:
        port_kill = (
            f"p=$(ss -tlnp 2>/dev/null | grep ':{server_port} ' | head -1 | sed -n 's/.*pid=\\([0-9]*\\).*/\\1/p'); "
            f'[ -n "$p" ] && pgid=$(ps -o pgid= -p "$p" 2>/dev/null | tr -d " ") && [ -n "$pgid" ] && sid=$(ps -o sid= -p "$p" 2>/dev/null | tr -d " ") && _audit_signal KILL port "$p" "$sid" "$pgid" port_kill && kill -9 -"$pgid" 2>/dev/null'
        )
    full_script = (
        "set +e; "
        f"{audit_definition}"
        f"base={path_quoted}; "
        f"pid=$(cat {pidfile_quoted} 2>/dev/null); "
        f'if [ -n "$pid" ]; then '
        f'pgid=$(ps -o pgid= -p "$pid" 2>/dev/null | tr -d " "); '
        f'sid=$(ps -o sid= -p "$pid" 2>/dev/null | tr -d " "); '
        f'self_sid=$(ps -o sid= -p $$ 2>/dev/null | tr -d " "); '
        f'session_matches=0; '
        f'case "$sid" in ""|*[!0-9]*) ;; *) '
        f'if [ "$sid" -gt 1 ] && [ "$sid" != "$self_sid" ] && '
        f'ps -eo sid=,args= 2>/dev/null | '
        f'awk -v sid="$sid" -v needle="$base" '
        f'\'$1 == sid && index($0, needle) {{ found=1 }} '
        f'END {{ exit(found ? 0 : 1) }}\'; then session_matches=1; fi ;; esac; '
        f'if [ "$session_matches" -eq 1 ]; then '
        f'for target_pid in $(pgrep -s "$sid" 2>/dev/null); do target_pgid=$(ps -o pgid= -p "$target_pid" 2>/dev/null | tr -d " "); _audit_signal TERM session "$target_pid" "$sid" "$target_pgid" remote_session_term; done; '
        f'pkill -TERM -s "$sid" 2>/dev/null; sleep 0.5; '
        f'for target_pid in $(pgrep -s "$sid" 2>/dev/null); do target_pgid=$(ps -o pgid= -p "$target_pid" 2>/dev/null | tr -d " "); _audit_signal KILL session "$target_pid" "$sid" "$target_pgid" remote_session_kill; done; '
        f'pkill -KILL -s "$sid" 2>/dev/null; '
        f'elif [ -n "$pgid" ]; then _audit_signal KILL process_group "$pid" "$sid" "$pgid" remote_process_group; kill -9 -"$pgid" 2>/dev/null; fi; '
        f"fi; "
        f'for target_pid in $(pgrep -f {path_quoted} 2>/dev/null); do target_sid=$(ps -o sid= -p "$target_pid" 2>/dev/null | tr -d " "); target_pgid=$(ps -o pgid= -p "$target_pid" 2>/dev/null | tr -d " "); _audit_signal KILL path_match "$target_pid" "$target_sid" "$target_pgid" remote_path_match; done; '
        f"pkill -9 -f {path_quoted} 2>/dev/null; "
        f'for target_pid in $(pgrep -f {id_quoted} 2>/dev/null); do target_sid=$(ps -o sid= -p "$target_pid" 2>/dev/null | tr -d " "); target_pgid=$(ps -o pgid= -p "$target_pid" 2>/dev/null | tr -d " "); _audit_signal KILL id_match "$target_pid" "$target_sid" "$target_pgid" remote_id_match; done; '
        f"pkill -9 -f {id_quoted} 2>/dev/null; "
        "sleep 1; " + (f"{port_kill}; " if port_kill else "") + "sleep 2"
    )

    try:
        r = run_remote(full_script)
        if r.returncode == 0:
            logger.info(
                "Killed remote Singularity process tree on %s (instance %s)",
                ssh_host,
                remote_instance_base,
            )
        else:
            out_parts = []
            if r.stdout:
                out_parts.append(f"stdout: {r.stdout[:500].strip()!r}")
            if r.stderr:
                out_parts.append(f"stderr: {r.stderr[:500].strip()!r}")
            logger.warning(
                "Kill remote script returned %s on %s (instance %s)%s",
                r.returncode,
                ssh_host,
                remote_instance_base,
                " — " + "; ".join(out_parts) if out_parts else " (no output)",
            )
    except subprocess.TimeoutExpired:
        logger.warning(
            "Kill remote Singularity script timed out (instance %s); processes may still be exiting.",
            remote_instance_base,
        )
    except Exception as e:
        logger.warning(
            "Failed to kill remote Singularity process tree (non-fatal): %s", e
        )


def _is_port_free_on_remote(ssh_host: str, port: int, timeout_sec: int = 10) -> bool:
    """Return True if nothing is listening on the given port on the remote host."""
    try:
        r = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                ssh_host,
                "ss -tln 2>/dev/null || netstat -tln 2>/dev/null",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        if r.returncode != 0:
            return False
        out = (r.stdout or "") + (r.stderr or "")
        # Match :PORT at word boundary (avoid 5050 matching 50501)
        suffix = f":{port}"
        for line in out.splitlines():
            idx = line.find(suffix)
            if idx < 0:
                continue
            after = line[idx + len(suffix) :]
            if not after or not after[0].isdigit():
                return False  # port is in use
        return True
    except Exception:
        return False


def _wait_for_remote_ssh_ready(ssh_host: str, context: str) -> None:
    """Block until SSH to remote host is available (or timeout if configured)."""
    start = time.time()
    attempt = 0
    timeout_sec = REMOTE_SSH_WAIT_TIMEOUT_SEC
    while True:
        attempt += 1
        detail = ""
        try:
            probe = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    f"ConnectTimeout={REMOTE_SSH_CONNECT_TIMEOUT_SEC}",
                    ssh_host,
                    "true",
                ],
                capture_output=True,
                text=True,
                timeout=max(REMOTE_SSH_CONNECT_TIMEOUT_SEC + 2, 6),
            )
            if probe.returncode == 0:
                elapsed = time.time() - start
                if attempt > 1:
                    logger.info(
                        "Remote SSH host %s became reachable for %s after %d attempt(s), %.1fs elapsed.",
                        ssh_host,
                        context,
                        attempt,
                        elapsed,
                    )
                return
            detail = (
                probe.stderr or probe.stdout or f"ssh returned {probe.returncode}"
            ).strip()
        except subprocess.TimeoutExpired:
            detail = (
                f"ssh probe timeout after {max(REMOTE_SSH_CONNECT_TIMEOUT_SEC + 2, 6)}s"
            )
        except Exception as e:
            detail = str(e)

        elapsed = time.time() - start
        if timeout_sec > 0 and elapsed >= timeout_sec:
            raise TimeoutError(
                f"Remote SSH host {ssh_host} unavailable for {context} after "
                f"{elapsed:.1f}s; last error: {detail}"
            )

        if attempt == 1 or attempt % REMOTE_SSH_LOG_EVERY == 0:
            if timeout_sec > 0:
                logger.warning(
                    "Remote SSH not ready on %s for %s (attempt %d, elapsed %.1fs/%ss): %s. "
                    "Retrying in %.1fs",
                    ssh_host,
                    context,
                    attempt,
                    elapsed,
                    timeout_sec,
                    detail,
                    REMOTE_SSH_RETRY_DELAY_SEC,
                )
            else:
                logger.warning(
                    "Remote SSH not ready on %s for %s (attempt %d, elapsed %.1fs): %s. "
                    "Retrying in %.1fs",
                    ssh_host,
                    context,
                    attempt,
                    elapsed,
                    detail,
                    REMOTE_SSH_RETRY_DELAY_SEC,
                )
        time.sleep(REMOTE_SSH_RETRY_DELAY_SEC)


def _has_kvm_on_remote(
    ssh_host: str, timeout_sec: int = REMOTE_KVM_CHECK_TIMEOUT_SEC
) -> Optional[bool]:
    """Return remote KVM status.

    Returns:
      True  -> /dev/kvm exists and is writable.
      False -> /dev/kvm is definitely missing/inaccessible on the remote host.
      None  -> could not verify due to transient SSH/probe failures.
    """

    def _cache_paths(host: str) -> Optional[tuple[Path, Path]]:
        state_dir = _workspace_state_dir()
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # KVM cache is disposable; preserve startup if workspace state
            # directory cannot be created by disabling caching for this probe.
            logger.warning(
                "Failed to create Singularity KVM state directory %s: %s; "
                "probing without cache",
                state_dir,
                exc,
            )
            return None
        host_key = _sanitize_host_key(host)
        return (
            state_dir / f".singularity_kvm_status_remote_{host_key}.json",
            state_dir / f".singularity_kvm_status_remote_{host_key}.lck",
        )

    def _classify_probe_result(
        returncode: int, stdout: str, stderr: str
    ) -> tuple[Optional[bool], str]:
        # test(1) command convention:
        #   0 => exists + writable
        #   1 => condition false (/dev/kvm missing or not writable)
        if returncode == 0:
            return True, ""
        if returncode == 1:
            return False, "remote /dev/kvm missing or not writable"

        out = (stdout or "").strip()
        err = (stderr or "").strip()
        combined = f"{out}\n{err}".lower()
        transient_markers = (
            "connection closed",
            "connection reset",
            "connection refused",
            "kex_exchange_identification",
            "operation timed out",
            "timed out",
            "temporary failure",
            "could not resolve hostname",
            "no route to host",
            "network is unreachable",
        )
        if returncode == 255 or any(marker in combined for marker in transient_markers):
            detail = err or out or f"ssh returned {returncode}"
            return None, detail

        # Unknown/non-test failure mode: treat as unverifiable.
        detail = err or out or f"ssh returned {returncode}"
        return None, detail

    cache_paths = (
        _cache_paths(ssh_host) if REMOTE_KVM_CACHE_TTL_SEC > 0 else None
    )
    cache_path = cache_paths[0] if cache_paths else None
    cache_lock_path = cache_paths[1] if cache_paths else None

    def _read_cached_status() -> tuple[bool, Optional[bool]]:
        if (
            cache_path is None
            or REMOTE_KVM_CACHE_TTL_SEC <= 0
            or not cache_path.exists()
        ):
            return False, None
        try:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            checked_at = float(payload.get("checked_at", 0))
            age = time.time() - checked_at
            if age < 0 or age > REMOTE_KVM_CACHE_TTL_SEC:
                return False, None
            status = payload.get("status")
            if status == "available":
                return True, True
            if status == "unavailable":
                return True, False
            if status == "unknown":
                return True, None
        except Exception:
            return False, None
        return False, None

    def _write_cached_status(status: Optional[bool], detail: str) -> None:
        if REMOTE_KVM_CACHE_TTL_SEC <= 0:
            return
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "checked_at": time.time(),
                "status": (
                    "available"
                    if status is True
                    else "unavailable"
                    if status is False
                    else "unknown"
                ),
                "host": ssh_host,
                "detail": detail[:500] if detail else "",
            }
            cache_path.write_text(json.dumps(payload), encoding="utf-8")
        except Exception:
            # Cache best-effort only; never fail provider init.
            return

    def _probe_with_retries() -> tuple[Optional[bool], str]:
        last_detail = ""
        connect_timeout = max(2, min(timeout_sec, REMOTE_KVM_CHECK_TIMEOUT_SEC))
        probe_timeout = max(3, min(timeout_sec, REMOTE_KVM_CHECK_TIMEOUT_SEC))
        for attempt in range(1, REMOTE_KVM_CHECK_RETRIES + 1):
            try:
                r = subprocess.run(
                    [
                        "ssh",
                        "-o",
                        "BatchMode=yes",
                        "-o",
                        f"ConnectTimeout={connect_timeout}",
                        ssh_host,
                        "test -e /dev/kvm && test -w /dev/kvm",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=probe_timeout,
                )
                status, detail = _classify_probe_result(
                    r.returncode, r.stdout or "", r.stderr or ""
                )
                if status is not None:
                    return status, detail
                last_detail = detail
            except subprocess.TimeoutExpired:
                last_detail = f"ssh probe timeout after {probe_timeout}s"
            except Exception as e:
                last_detail = str(e)

            if attempt < REMOTE_KVM_CHECK_RETRIES:
                time.sleep(REMOTE_KVM_CHECK_RETRY_DELAY_SEC)
        return None, last_detail

    if cache_path is None or cache_lock_path is None:
        status, _detail = _probe_with_retries()
        return status

    try:
        cache_lock = FileLock(str(cache_lock_path))
        with cache_lock.acquire(timeout=REMOTE_KVM_CACHE_LOCK_TIMEOUT_SEC):
            cache_hit, cached = _read_cached_status()
            if cache_hit:
                return cached
            status, detail = _probe_with_retries()
            _write_cached_status(status, detail)
            return status
    except (FileLockTimeout, OSError):
        # Do not block startup if lock is contended; probe directly.
        status, _detail = _probe_with_retries()
        return status
