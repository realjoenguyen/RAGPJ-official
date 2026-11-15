"""VM recovery polling and diagnostics for GT-rollout snapshots."""

from __future__ import annotations

import logging
import os
import time

from desktop_env.controllers.host_control import restart_guest_http_server

logger = logging.getLogger("desktopenv.agent")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return float(default)
    try:
        value = float(raw)
        if value < 0:
            raise ValueError("must be >= 0")
        return value
    except Exception:
        logger.warning("GT-Rollout: invalid %s=%r; using %.1f", name, raw, default)
        return float(default)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return int(default)
    try:
        value = int(raw)
        if value < 0:
            raise ValueError("must be >= 0")
        return value
    except Exception:
        logger.warning("GT-Rollout: invalid %s=%r; using %d", name, raw, default)
        return int(default)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _qga_client_for_agent(agent):
    qga = getattr(agent, "_qga_client", None)
    if qga is not None:
        return qga
    controller = getattr(agent, "_controller", None)
    return getattr(controller, "_qga_client", None)


def probe_guest_qga(
    host: str,
    port: int,
    ssh_host: str | None = None,
    timeout_s: float = 5.0,
) -> bool:
    try:
        from scripts.python.qemu import QGAGuestAgent

        qga = QGAGuestAgent(
            host=host,
            port=int(port),
            ssh_host=ssh_host,
            timeout=timeout_s,
        )
        try:
            qga.connect()
            qga.ping(timeout=timeout_s)
            return True
        finally:
            qga.close()
    except Exception:
        return False


def probe_guest_ssh(*args, **kwargs) -> bool:
    del args, kwargs
    return False


def _restart_guest_http_from_endpoint(agent, context: str) -> bool:
    ssh_ep = getattr(agent, "_vm_ssh_endpoint", None)
    if not ssh_ep:
        logger.info(
            "GT-Rollout: guest HTTP restart skipped at %s; SSH endpoint not wired",
            context,
        )
        return False
    vm_ip, ssh_port = ssh_ep
    wait_s = _env_float("OSWORLD_GUEST_SERVER_RESTART_WAIT_S", 5.0)
    return restart_guest_http_server(
        vm_ip,
        int(ssh_port),
        context=context,
        wait_s=wait_s,
    )


def _restart_guest_server_via_ssh(agent, context: str) -> bool:
    return _restart_guest_http_from_endpoint(agent, context)


def _start_guest_server_after_loadvm(agent, context: str = "post-loadvm") -> bool:
    return _restart_guest_server_via_ssh(agent, context)


def _host_side_vm_responsive(agent, snapshot_mgr) -> bool:
    return _host_control_plane_ready(agent, snapshot_mgr)


def _host_control_plane_ready(agent, snapshot_mgr) -> bool:
    if not (
        _env_flag("OSWORLD_CPLUS_HOST_HEALTH_FIRST", False)
        or _env_flag("OSWORLD_QGA_HOT_PATH", False)
    ):
        return False
    if snapshot_mgr is None:
        return False
    try:
        status = snapshot_mgr.info_status()
        if "paused" in str(status):
            logger.warning(
                "GT-Rollout: VM paused after loadvm under C+ health check (%s), issuing cont",
                str(status).strip(),
            )
            snapshot_mgr.cont_vm()
            time.sleep(0.2)
            status = snapshot_mgr.info_status()
        if "running" not in str(status):
            logger.warning("GT-Rollout: C+ QMP health not running: %s", status)
            return False
    except Exception as e:
        logger.warning("GT-Rollout: C+ QMP health check failed: %s", e)
        return False

    qga = _qga_client_for_agent(agent)
    if qga is None:
        endpoint = getattr(agent, "_qga_endpoint", None)
        if endpoint:
            try:
                host, port, ssh_host = endpoint
            except ValueError:
                host, port = endpoint[:2]
                ssh_host = None
            if probe_guest_qga(host, int(port), ssh_host=ssh_host):
                logger.info("GT-Rollout: VM recovery satisfied by QMP + QGA probe")
                return True
        logger.warning("GT-Rollout: C+ health requested but no QGA client is wired")
        return False
    try:
        qga.ping(timeout=_env_float("OSWORLD_QGA_PING_TIMEOUT", 2.0))
        logger.info("GT-Rollout: VM recovery satisfied by QMP status + QGA ping")
        return True
    except Exception as e:
        logger.warning("GT-Rollout: C+ QGA ping failed: %s", e)
        return False


def _poll_vm_responsive(
    server_url: str,
    max_attempts: int,
    total_budget_s: float,
    interval_s: float,
    connect_timeout_s: float,
    read_timeout_s: float,
    start_mono: float,
) -> bool:
    """Poll a cheap server endpoint until the VM server responds with 200.

    Returns True on success, False if all attempts or the time budget are
    exhausted without a successful response.
    """
    from desktop_env.controllers.python import _make_rst_session

    session = _make_rst_session()
    try:
        for attempt_idx in range(max_attempts):
            remaining_s = None
            if total_budget_s > 0:
                remaining_s = max(0.0, total_budget_s - (time.monotonic() - start_mono))
                if remaining_s <= 0:
                    break
            req_budget = max(0.1, remaining_s) if remaining_s is not None else None
            try:
                timeout = (
                    connect_timeout_s,
                    read_timeout_s,
                )
                if req_budget is not None:
                    timeout = (
                        min(connect_timeout_s, req_budget),
                        min(read_timeout_s, req_budget),
                    )
                r = session.get(
                    f"{server_url}/platform",
                    timeout=timeout,
                    headers={"Connection": "close"},
                )
                if r.status_code == 200:
                    return True
            except Exception:
                pass
            if attempt_idx + 1 >= max_attempts:
                break
            if total_budget_s > 0:
                remaining_s = max(0.0, total_budget_s - (time.monotonic() - start_mono))
                if remaining_s <= 0:
                    break
                time.sleep(min(interval_s, remaining_s))
            else:
                time.sleep(interval_s)
        return False
    finally:
        session.close()


def _log_guest_flask_stack(agent, context: str) -> None:
    """SSH into the guest and capture flask's kernel stack + thread state.

    Out-of-band reach-in: called when flask on :server_port has stopped
    responding to HTTP. Uses the guest-side sshd (baked into the image via
    `bake_vm_packages.py --enable-sshd`) on host port ``agent._vm_ssh_endpoint``,
    which forwards to guest:22. Independent of the stuck flask port.

    Captures: flask PIDs, per-thread /proc/<pid>/task/<tid>/stack, status,
    recent dmesg, TCP listener state, CPU load. Everything best-effort —
    swallow all errors, never mask the caller's InstanceFailedError.
    """
    if (
        _env_flag("OSWORLD_QGA_HOT_PATH", False)
        or _env_flag("OSWORLD_QGA_STRICT", False)
        or _env_flag("OSWORLD_CPLUS_HOST_HEALTH_FIRST", False)
    ) and not _env_flag("GUEST_SSH_DIAG_IN_QGA_HOT_PATH", False):
        logger.info(
            "Guest flask stack at %s: skipping guest SSH diagnostic under QGA hot path",
            context,
        )
        return
    ssh_ep = getattr(agent, "_vm_ssh_endpoint", None)
    if not ssh_ep:
        logger.info(
            "Guest flask stack at %s: SSH endpoint not wired (agent._vm_ssh_endpoint is None) — skipping",
            context,
        )
        return
    vm_ip, ssh_port = ssh_ep
    # Single remote script: find flask PIDs, dump every thread's kernel stack
    # + wchan, list open TCP sockets of the flask PID, uptime, recent dmesg.
    remote = r"""
set +e
PIDS=$(pgrep -f '^/usr/bin/python /home/user/server/main\.py$' 2>/dev/null | sort -n | tr '\n' ' ')
echo "=FLASK_PIDS= $PIDS"
uptime
echo "=SS_LISTEN="
ss -tlnp 2>/dev/null | head -15
echo "=SS_ESTAB="
ss -tanp 2>/dev/null | grep -E '(5000|ESTAB|LISTEN)' | head -20
for P in $PIDS; do
  echo "=PID_STATUS_${P}="
  head -20 /proc/${P}/status 2>/dev/null
  echo "=PID_WCHAN_${P}= $(cat /proc/${P}/wchan 2>/dev/null)"
  echo "=PID_STACK_${P}="
  echo password | sudo -S cat /proc/${P}/stack 2>/dev/null | head -20
  # Per-thread stacks: for the server process only (biggest pid)
done
# Heaviest pid is the server (reloader has lower pid with fewer threads)
SRV=$(echo "$PIDS" | awk '{print $NF}')
echo "=SERVER_PID= $SRV"
if [ -n "$SRV" ] && [ -d "/proc/$SRV/task" ]; then
  NUM_THR=$(ls /proc/${SRV}/task 2>/dev/null | wc -l)
  echo "=NUM_THREADS= $NUM_THR"
  # Dump stack of each thread (cap at 30 to avoid log flood)
  I=0
  for T in /proc/${SRV}/task/*; do
    I=$((I+1)); [ $I -gt 30 ] && { echo "...more threads truncated"; break; }
    TID=$(basename $T)
    COMM=$(cat $T/comm 2>/dev/null)
    WCHAN=$(cat $T/wchan 2>/dev/null)
    echo "--thread tid=$TID comm=$COMM wchan=$WCHAN--"
    echo password | sudo -S cat $T/stack 2>/dev/null | head -10
  done
fi
echo "=DMESG_TAIL="
echo password | sudo -S dmesg 2>/dev/null | tail -10 || journalctl -k -n 10 2>/dev/null | tail -10 || true
"""
    import shutil

    if not shutil.which("sshpass"):
        logger.info(
            "Guest flask stack at %s: sshpass not installed on worker — skipping",
            context,
        )
        return
    cmd = [
        "sshpass",
        "-p",
        "password",
        "ssh",
        "-p",
        str(ssh_port),
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "BatchMode=no",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ConnectTimeout=5",
        f"user@{vm_ip}",
        remote,
    ]
    try:
        import subprocess

        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        out = (r.stdout or "")[-8000:]  # tail 8KB; per-request log line cap
        err = (r.stderr or "")[-500:]
        logger.error(
            "Guest flask stack at %s (ssh rc=%d stderr=%r):\n%s",
            context,
            r.returncode,
            err,
            out,
        )
    except Exception as e:
        logger.info("Guest flask stack at %s: ssh reach-in failed: %s", context, e)


def _log_host_diag_at_failure(agent, context: str) -> None:
    """Best-effort host diagnostics before raising InstanceFailedError."""
    try:
        _controller = getattr(agent, "_controller", None)
        if _controller is not None and hasattr(_controller, "_host_side_diag"):
            h = _controller._host_side_diag()
            iostat_hot = h.get("iostat_hot") or []
            top_threads = h.get("top_threads") or []
            logger.info(
                "Host diag at %s: qemu_pid=%s iostat_hot=%s fw2=%s top_threads=%s",
                context,
                h.get("qemu_pid"),
                iostat_hot or h.get("iostat_err"),
                h.get("fin_wait2", 0),
                [(t.get("comm"), t.get("u", 0) + t.get("s", 0)) for t in top_threads],
            )
        if _controller is not None and hasattr(
            _controller, "get_guest_memory_snapshot"
        ):
            snap = _controller.get_guest_memory_snapshot(f"at-{context}")
            if snap:
                logger.info(
                    "Guest RAM at %s: used=%.0fMB/%.0fMB, available=%.0fMB, swap=%.0fMB",
                    context,
                    snap.get("mem_used_mb", 0),
                    snap.get("mem_total_mb", 0),
                    snap.get("mem_available_mb", 0),
                    snap.get("swap_used_mb", 0),
                )
    except Exception as e:
        logger.debug("Host diag at %s failed: %s", context, e)


def wait_for_vm_recovery(
    agent,
    max_attempts: int = 30,
    *,
    snapshot_mgr=None,
    snapshot_name: str | None = None,
) -> bool:
    """Wait for VM to be responsive after loadvm.

    When *snapshot_mgr* and *snapshot_name* are provided and the first
    recovery poll fails, a second ``loadvm`` is attempted followed by
    another poll cycle.  If the VM is still unresponsive after the retry,
    ``InstanceFailedError`` is raised so the task fails immediately
    instead of wasting minutes on cascading timeouts downstream.
    """
    from mm_agents.gta1.utils.errors import InstanceFailedError

    total_budget_s = _env_float("GT_ROLLOUT_VM_RECOVERY_TOTAL_BUDGET_S", 120.0)
    interval_s = _env_float("GT_ROLLOUT_VM_RECOVERY_INTERVAL", 0.5)
    connect_timeout_s = _env_float("GT_ROLLOUT_VM_RECOVERY_CONNECT_TIMEOUT", 2.0)
    read_timeout_s = _env_float("GT_ROLLOUT_VM_RECOVERY_READ_TIMEOUT", 2.0)
    max_attempts = min(
        max_attempts,
        max(1, _env_int("GT_ROLLOUT_VM_RECOVERY_MAX_ATTEMPTS", 8)),
    )
    start_mono = time.monotonic()

    if not agent._server_url:
        time.sleep(min(2.0, total_budget_s) if total_budget_s > 0 else 2.0)
        return True

    # Kill stale host-side HTTP connections BEFORE polling.
    # After loadvm QEMU's SLiRP TCP state is rolled back but host sockets
    # persist in urllib3 connection pools.  Reusing them causes 20s+ hangs.
    _controller = getattr(agent, "_controller", None)
    if _controller is not None and hasattr(_controller, "close_connections"):
        _controller.close_connections()

    host_health_requested = _env_flag(
        "OSWORLD_CPLUS_HOST_HEALTH_FIRST", False
    ) or _env_flag("OSWORLD_QGA_HOT_PATH", False)
    if host_health_requested and _host_side_vm_responsive(agent, snapshot_mgr):
        return True
    if host_health_requested and (
        _env_flag("OSWORLD_QGA_STRICT", False)
        or _env_flag("OSWORLD_QGA_HOT_PATH", False)
    ):
        _log_host_diag_at_failure(agent, "qmp-qga-health-failed")
        raise InstanceFailedError(
            "VM recovery failed via QMP/QGA strict hot path; "
            "not falling back to Flask /platform polling"
        )

    _restart_guest_server_via_ssh(agent, "post-loadvm")
    ok = _poll_vm_responsive(
        agent._server_url,
        max_attempts,
        total_budget_s,
        interval_s,
        connect_timeout_s,
        read_timeout_s,
        start_mono,
    )
    if ok:
        return True

    elapsed_first = time.monotonic() - start_mono

    if _restart_guest_server_via_ssh(agent, "post-loadvm-retry"):
        if _controller is not None and hasattr(_controller, "close_connections"):
            _controller.close_connections()
        retry_restart_start = time.monotonic()
        ok = _poll_vm_responsive(
            agent._server_url,
            max_attempts,
            total_budget_s,
            interval_s,
            connect_timeout_s,
            read_timeout_s,
            retry_restart_start,
        )
        if ok:
            logger.info(
                "GT-Rollout: VM recovered after guest HTTP restart (%.1fs total)",
                time.monotonic() - start_mono,
            )
            return True

    # --- Recovery sequence when snapshot_mgr is available ---
    #   Step 0: check if VM is paused (e.g. stuck in "restore-vm") and resume
    #   Step A: toggle the guest NIC off/on (clears stale TCP state)
    #   Step B: poll again (lighter fix — works if the Flask server was just stuck)
    #   Step C: if still dead, retry full loadvm + NIC reset + poll
    if snapshot_mgr is not None and snapshot_name is not None:
        # Step 0: resume VM if paused (loadvm can leave it in "paused (restore-vm)")
        try:
            status = snapshot_mgr.info_status()
            if "paused" in status:
                logger.warning(
                    "GT-Rollout: VM is paused after loadvm (%s), issuing cont",
                    status.strip(),
                )
                snapshot_mgr.cont_vm()
                time.sleep(0.5)
                status2 = snapshot_mgr.info_status()
                if "paused" in status2:
                    # cont didn't help — loadvm silently failed (0.00s completion
                    # is a telltale sign). The VM is stuck in restore-vm and won't
                    # recover via NIC reset or retry loadvm. Fail fast.
                    logger.error(
                        "GT-Rollout: VM still paused after cont (%s). "
                        "loadvm likely failed silently. Raising InstanceFailedError.",
                        status2.strip(),
                    )
                    _log_host_diag_at_failure(agent, "vm-paused-after-loadvm")
                    _log_guest_flask_stack(agent, "vm-paused-after-loadvm")
                    raise InstanceFailedError(
                        f"VM stuck in paused state after loadvm + cont "
                        f"({status2.strip()})"
                    )
        except InstanceFailedError:
            raise
        except Exception as e:
            logger.warning("GT-Rollout: cont_vm check failed: %s", e)

        # Step A: NIC reset — often sufficient to unblock a stuck Flask server
        try:
            snapshot_mgr.reset_guest_network()
        except Exception as e:
            logger.warning(
                "GT-Rollout: NIC reset failed after %.1fs: %s", elapsed_first, e
            )

        # Step B: poll after NIC reset
        nic_reset_start = time.monotonic()
        ok = _poll_vm_responsive(
            agent._server_url,
            max_attempts,
            total_budget_s,
            interval_s,
            connect_timeout_s,
            read_timeout_s,
            nic_reset_start,
        )
        if ok:
            logger.info(
                "GT-Rollout: VM recovered after NIC reset (%.1fs total)",
                time.monotonic() - start_mono,
            )
            return True

        # Step C: full loadvm retry + NIC reset
        elapsed_after_nic = time.monotonic() - start_mono
        logger.warning(
            "GT-Rollout: VM still unresponsive after NIC reset (%.1fs), "
            "retrying loadvm '%s'...",
            elapsed_after_nic,
            snapshot_name,
        )
        if hasattr(snapshot_mgr, "_reconnect"):
            try:
                snapshot_mgr._reconnect()
            except Exception as reconn_err:
                logger.warning(
                    "GT-Rollout: monitor reconnect before retry loadvm failed: %s",
                    reconn_err,
                )
        try:
            snapshot_mgr.loadvm(snapshot_name)
        except Exception as e:
            logger.error("GT-Rollout: retry loadvm '%s' failed: %s", snapshot_name, e)
            _log_host_diag_at_failure(agent, "retry-loadvm-failed")
            raise InstanceFailedError(
                f"VM unresponsive after loadvm and retry loadvm also failed: {e}"
            ) from e

        # Close stale connections again after retry loadvm
        if _controller is not None and hasattr(_controller, "close_connections"):
            _controller.close_connections()

        _restart_guest_http_from_endpoint(agent, "post-loadvm-retry")
        if host_health_requested and _host_side_vm_responsive(agent, snapshot_mgr):
            logger.info(
                "GT-Rollout: VM recovered by host-side health after retry loadvm"
            )
            return True

        # Resume VM if paused after retry loadvm
        try:
            status = snapshot_mgr.info_status()
            if "paused" in status:
                logger.warning(
                    "GT-Rollout: VM paused after retry loadvm (%s), issuing cont",
                    status.strip(),
                )
                snapshot_mgr.cont_vm()
                time.sleep(0.5)
                status2 = snapshot_mgr.info_status()
                if "paused" in status2:
                    logger.error(
                        "GT-Rollout: VM still paused after retry loadvm + cont (%s). "
                        "Raising InstanceFailedError.",
                        status2.strip(),
                    )
                    _log_host_diag_at_failure(agent, "vm-paused-after-retry-loadvm")
                    _log_guest_flask_stack(agent, "vm-paused-after-retry-loadvm")
                    raise InstanceFailedError(
                        f"VM stuck in paused state after retry loadvm + cont "
                        f"({status2.strip()})"
                    )
        except InstanceFailedError:
            raise
        except Exception as e:
            logger.warning("GT-Rollout: cont_vm after retry loadvm failed: %s", e)

        try:
            snapshot_mgr.reset_guest_network()
        except Exception:
            pass

        retry_start = time.monotonic()
        ok = _poll_vm_responsive(
            agent._server_url,
            max_attempts,
            total_budget_s,
            interval_s,
            connect_timeout_s,
            read_timeout_s,
            retry_start,
        )
        if ok:
            logger.info(
                "GT-Rollout: VM recovered after loadvm retry (%.1fs total)",
                time.monotonic() - start_mono,
            )
            return True

        total_elapsed = time.monotonic() - start_mono
        logger.error(
            "GT-Rollout: VM still unresponsive after loadvm retry "
            "(%.1fs total, url=%s). Raising InstanceFailedError.",
            total_elapsed,
            agent._server_url,
        )
        _log_host_diag_at_failure(agent, "vm-unresponsive-after-retry")
        _log_guest_flask_stack(agent, "vm-unresponsive-after-retry")
        raise InstanceFailedError(
            f"VM unresponsive after loadvm + retry "
            f"({total_elapsed:.1f}s, url={agent._server_url})"
        )

    logger.warning(
        "GT-Rollout: VM recovery timed out after %.1fs (attempts=%d, url=%s)",
        elapsed_first,
        max_attempts,
        agent._server_url,
    )
    return False
