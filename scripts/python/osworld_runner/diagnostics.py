from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from functools import lru_cache
from typing import Optional


@lru_cache(maxsize=1)
def _worker_host() -> str:
    return socket.gethostname()


import requests

from desktop_env.qga_policy import qga_allowed_for_current_mode
from .common import logger


def _probe_guest_memory(env, step_idx):
    """Best-effort probe of guest VM memory. Returns (available_mb, used_mb) or (None, None)."""
    command = "awk '/MemTotal/{t=$2} /MemAvailable/{a=$2} END{print t,a}' /proc/meminfo"
    controller = getattr(env, "controller", None)
    qga = getattr(controller, "_qga_client", None) if controller is not None else None
    qga_first = os.environ.get("OSWORLD_QGA_EXECUTE_FIRST", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
    }
    qga_strict = os.environ.get("OSWORLD_QGA_STRICT", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
    }
    if qga_allowed_for_current_mode() and qga_first and qga is not None:
        try:
            result = qga.guest_exec(
                "/bin/bash",
                ["-lc", command],
                timeout=5,
            )
            if int(result.get("returncode", 0)) == 0:
                parts = (result.get("output") or "").strip().split()
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    total_mb = int(parts[0]) // 1024
                    avail_mb = int(parts[1]) // 1024
                    used_mb = max(0, total_mb - avail_mb)
                    logger.info(
                        "Guest VM MemAvailable via QGA: %d MB, Used: %d MB (of %d MB)",
                        avail_mb,
                        used_mb,
                        total_mb,
                    )
                    return avail_mb, used_mb
        except Exception as e:
            logger.debug(
                "QGA guest memory probe failed at step %d: %s", step_idx + 1, e
            )
        if qga_strict:
            return None, None

    try:
        resp = requests.post(
            env.controller.http_server + "/execute",
            headers={"Content-Type": "application/json"},
            json={
                "command": [
                    "bash",
                    "-c",
                    command,
                ],
                "shell": False,
            },
            timeout=5,
        )
        if resp.status_code == 200:
            parts = resp.json().get("output", "").strip().split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                total_mb = int(parts[0]) // 1024
                avail_mb = int(parts[1]) // 1024
                used_mb = max(0, total_mb - avail_mb)
                logger.info(
                    "Guest VM MemAvailable: %d MB, Used: %d MB (of %d MB)",
                    avail_mb,
                    used_mb,
                    total_mb,
                )
                if avail_mb < 300:
                    logger.warning(
                        "Guest VM LOW MEMORY: %d MB (step %d)", avail_mb, step_idx + 1
                    )
                return avail_mb, used_mb
    except Exception:
        pass
    return None, None


def _read_cgroup_memory():
    """Return (used_mb, limit_mb, source) from the slurm cgroup, or None.

    On a SLURM-allocated host /proc/meminfo reflects the whole physical node,
    not the job's cgroup limit, so it gives a misleading "lots of free RAM"
    reading while the cgroup is OOM-killing things. Walk up the cgroup tree
    to find the nearest enclosing memory.max that is a real number.
    """
    try:
        with open("/proc/self/cgroup", "r") as f:
            # cgroup v2: "0::/path/to/cgroup"
            line = f.readline().strip()
        rel = line.split("::", 1)[-1].lstrip("/")
        node = os.path.join("/sys/fs/cgroup", rel)
        limit_mb = None
        used_mb = None
        cur_node = node
        while cur_node and cur_node.startswith("/sys/fs/cgroup"):
            mc = os.path.join(cur_node, "memory.current")
            mm = os.path.join(cur_node, "memory.max")
            if used_mb is None and os.path.exists(mc):
                try:
                    used_mb = int(open(mc).read().strip()) // (1024 * 1024)
                except Exception:
                    pass
            if os.path.exists(mm):
                try:
                    raw = open(mm).read().strip()
                    if raw != "max":
                        limit_mb = int(raw) // (1024 * 1024)
                        break
                except Exception:
                    pass
            parent = os.path.dirname(cur_node)
            if parent == cur_node:
                break
            cur_node = parent
        if used_mb is None:
            return None
        # If cgroup memory.max is unlimited ("max" at every level), fall back:
        # 1) SLURM_MEM_PER_NODE which reflects the --mem= request
        # 2) /proc/meminfo MemTotal (physical RAM = effective limit when uncapped)
        if limit_mb is None:
            slurm_mem = os.environ.get("SLURM_MEM_PER_NODE")
            if slurm_mem:
                try:
                    limit_mb = int(slurm_mem)  # already in MB
                except ValueError:
                    pass
        if limit_mb is None:
            try:
                with open("/proc/meminfo", "r") as f:
                    for line in f:
                        if line.startswith("MemTotal:"):
                            limit_mb = int(line.split()[1]) // 1024
                            break
            except Exception:
                pass
        return used_mb, limit_mb, node
    except Exception:
        return None


def _probe_vm_count(env, step_idx: int) -> None:
    """Log the number of qemu VMs on the worker's VM host.

    Uses the same pgrep-based probe as the error-path `_get_vm_count_summary`,
    but called once per step so we can see counts rise/fall in real time
    instead of only at failure. Best-effort: any failure is swallowed.
    """
    try:
        provider = getattr(env, "provider", None)
        if provider is None:
            return
        # Remote singularity host, or None for local.
        remote_host = getattr(provider, "_remote_vm_host", None)
        host_label = remote_host if remote_host and remote_host != "local" else "local"
        # Lazy import: worker_helpers lives under scripts/python/gta1.
        # lib_run_single is reached from many entry points, so avoid a
        # top-level dependency — only import when this probe runs.
        from gta1.preflight import (
            singularity_host_running_vm_count,
            singularity_host_max_vms,
        )

        count = singularity_host_running_vm_count(remote_host)
        if count is None:
            return
        cap = singularity_host_max_vms(remote_host)
        logger.info(
            "VM count before step %d: host=%s active_vms=%d/%d",
            step_idx + 1,
            host_label,
            count,
            cap,
        )
        if count > cap:
            logger.warning(
                "VM count over cap on %s: %d/%d — host overcommitted",
                host_label,
                count,
                cap,
            )
    except Exception as _e:
        logger.debug("_probe_vm_count failed: %s", _e)


_REMOTE_PROBE_SSH_OPTIONS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ServerAliveInterval=30",
]
_MONITOR_HOST_PROBE_SCRIPT = os.path.abspath(
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "..",
        "..",
        "..",
        "monitor",
        "monitor_host_probe.py",
    )
)


def _format_host_pressure_line(info: dict, host_label: str) -> str:
    """One-line summary matching the monitor UI shape.

    Example:
      Host pressure [vmhost1]: 128 cores (load 42.10, user 18.3/128 (14.3%)),
      RAM (user) 412.1G/900.0G slurm×2 (45.8%), io sda 82.4% (r 12.3 w 418.7 MB/s)
    """

    def _g(b):
        return None if b is None else b / (1024**3)

    user = info.get("ram_user") or "user"
    cores = info.get("cpu_allocated")
    load1 = info.get("load1")
    cpu_used = info.get("user_cpu_cores_used")
    ram_u_g = _g(info.get("ram_used_bytes"))
    ram_t_g = _g(info.get("ram_total_bytes"))
    slurm_n = info.get("ram_slurm_job_count") or 0
    io_dev = info.get("io_hot_dev")
    io_util = info.get("io_hot_util_pct")
    io_r = info.get("io_hot_read_mbs")
    io_w = info.get("io_hot_write_mbs")

    parts: list[str] = []
    cpu_part = f"{cores} cores" if cores is not None else "? cores"
    if load1 is not None:
        if cpu_used is not None and cores:
            cpu_pct = round(100.0 * cpu_used / cores, 1)
            cpu_part += (
                f" (load {load1:.2f}, {user} {cpu_used:.1f}/{cores} ({cpu_pct}%))"
            )
        else:
            cpu_part += f" (load {load1:.2f})"
    parts.append(cpu_part)

    if ram_u_g is not None and ram_t_g:
        ram_pct = round(100.0 * ram_u_g / ram_t_g, 1)
        slurm_tag = f" slurm×{slurm_n}" if slurm_n else ""
        parts.append(
            f"RAM ({user}) {ram_u_g:.1f}G/{ram_t_g:.1f}G{slurm_tag} ({ram_pct}%)"
        )

    if io_dev and io_util is not None:
        io_r_txt = f"{io_r:.1f}" if io_r is not None else "?"
        io_w_txt = f"{io_w:.1f}" if io_w is not None else "?"
        parts.append(f"io {io_dev} {io_util:.1f}% (r {io_r_txt} w {io_w_txt} MB/s)")

    return f"Host pressure [{host_label}]: " + ", ".join(parts)


def _get_vm_host_label(env) -> Optional[str]:
    """Return the VM's real host (e.g. 'vmhost1'), or None for local."""
    try:
        provider = getattr(env, "provider", None)
        if provider is None:
            return None
        rh = getattr(provider, "_remote_vm_host", None)
        if rh and rh != "local":
            return rh
    except Exception:
        pass
    return None


def _sample_host_pressure(env) -> Optional[str]:
    """Return a one-line host-pressure summary for the VM's real host.

    For remote VMs (e.g. ``--providers vmhost1:N``) the worker process
    runs on gpu-node10 but the VM lives on vmhost1 — reading the worker's
    own cgroup tells us nothing about whether vmhost1 is the bottleneck.
    This helper detects the VM's real host via the provider's
    ``_remote_vm_host`` attribute (same pattern as ``_probe_vm_count``) and:

      * remote: runs ``monitor/monitor_host_probe.py`` via SSH and parses
        its JSON output (user-scoped RAM/CPU/IO on that host);
      * local: imports and calls ``monitor_host_probe.probe()`` in-process
        to avoid subprocess overhead.

    Returns the formatted one-liner, or None on any failure.
    """
    remote_host = _get_vm_host_label(env)

    try:
        if remote_host is not None:
            proc = subprocess.run(
                [
                    "ssh",
                    *_REMOTE_PROBE_SSH_OPTIONS,
                    remote_host,
                    "python3",
                    _MONITOR_HOST_PROBE_SCRIPT,
                ],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            raw = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
            if not raw:
                logger.warning(
                    "Host pressure probe returned empty on %s (rc=%d)",
                    remote_host,
                    proc.returncode,
                )
                return None
            info = json.loads(raw.splitlines()[-1])
            return _format_host_pressure_line(info, remote_host)

        # Local path: call probe() directly instead of spawning a subprocess.
        try:
            from monitor.monitor_host_probe import probe as _probe
        except Exception:
            return None
        info = _probe()
        host_label = info.get("hostname") or "local"
        return _format_host_pressure_line(info, host_label)
    except subprocess.TimeoutExpired:
        logger.warning(
            "Host pressure probe TIMEOUT on %s",
            remote_host or "local",
        )
        return None
    except Exception as _e:
        logger.debug(
            "Host pressure probe failed on %s: %s",
            remote_host or "local",
            _e,
        )
        return None


def _probe_host_pressure(env) -> None:
    """Log CPU/RAM/IO pressure for the host actually running this task's VM.

    Falls back to the old local cgroup probe if the monitor probe is
    unavailable (e.g. in a fresh checkout without monitor/ on sys.path).
    """
    line = _sample_host_pressure(env)
    if line is not None:
        logger.info(line)
    else:
        _probe_host_memory()


def _probe_host_memory():
    """Probe host available memory. Prefers cgroup (slurm job) over /proc/meminfo.

    Fallback path when the user-scoped monitor probe is unavailable;
    only reads the worker process's own cgroup, so for remote VMs this is
    the wrong host and the numbers are misleading. Prefer
    ``_probe_host_pressure(env)``.

    Returns available MB or None.
    """
    cg = _read_cgroup_memory()
    if cg is not None:
        used_mb, limit_mb, src = cg
        if limit_mb:
            avail_mb = max(0, limit_mb - used_mb)
            pct_used = round(100 * used_mb / limit_mb, 1)
            host = _worker_host()
            logger.info(
                "Cgroup mem [%s]: %d MB used / %d MB limit (%.1f%% used, %d MB free) [%s]",
                host,
                used_mb,
                limit_mb,
                pct_used,
                avail_mb,
                src,
            )
            if avail_mb < 4096:
                logger.warning(
                    "Cgroup LOW MEMORY [%s]: only %d MB free under cgroup limit",
                    host,
                    avail_mb,
                )
            return avail_mb
        # No enclosing limit found; fall through to /proc/meminfo and just
        # report current cgroup usage for visibility.
        logger.info(
            "Cgroup mem usage [%s]: %d MB (no enclosing memory.max)",
            _worker_host(),
            used_mb,
        )

    try:
        with open("/proc/meminfo", "r") as f:
            meminfo = f.read()
        mem_avail = None
        mem_total = None
        for line in meminfo.splitlines():
            if line.startswith("MemAvailable:"):
                mem_avail = int(line.split()[1]) // 1024
            elif line.startswith("MemTotal:"):
                mem_total = int(line.split()[1]) // 1024
        if mem_avail is not None:
            pct_used = (
                round(100 * (1 - mem_avail / mem_total), 1) if mem_total else None
            )
            host = _worker_host()
            logger.info(
                "Host MemAvailable [%s] (node, NOT cgroup): %d MB / %s MB (%.1f%% used)",
                host,
                mem_avail,
                mem_total or "?",
                pct_used or 0,
            )
            if mem_avail < 2048:
                logger.warning("Host LOW MEMORY [%s]: %d MB available", host, mem_avail)
            return mem_avail
    except Exception:
        pass
    return None


def _get_vm_probe_base(env):
    return getattr(env.controller, "http_server", None) or f"http://{env.vm_ip}:5000"


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _pre_eval_hot_path_requested() -> bool:
    if not qga_allowed_for_current_mode():
        return False
    return (
        _env_flag("OSWORLD_CPLUS_HOST_HEALTH_FIRST", False)
        or _env_flag("OSWORLD_QGA_HOT_PATH", False)
        or _env_flag("OSWORLD_QEMU_SCREENSHOT_ROLLOUT", False)
    )


def _pre_eval_hot_path_strict() -> bool:
    if not qga_allowed_for_current_mode():
        return False
    return _env_flag("OSWORLD_QGA_STRICT", False) or _env_flag(
        "OSWORLD_QEMU_SCREENSHOT_STRICT", False
    )


def _screendump_png(mgr):
    try:
        return mgr.screendump_png(timeout=10.0)
    except TypeError:
        return mgr.screendump_png()


def _pre_eval_hot_path_ready(env) -> bool:
    """Return True when the VM is healthy through the C+ host-side hot path.

    This intentionally avoids Flask HTTP. At the end of a task, completed guest
    state must not be rejected just because the disposable in-guest control
    server wedged. QMP proves the VM is running, QGA proves guest command
    execution is available, and QEMU screendump proves the display is readable.
    """
    if not _pre_eval_hot_path_requested():
        return False

    controller = getattr(env, "controller", None)
    mgr = getattr(controller, "_qemu_snapshot_mgr", None) if controller else None
    if controller is None or mgr is None:
        # Not a VM failure — just means the hot path wasn't set up (e.g. env
        # was rebuilt mid-task, QMP socket dropped during parallel rollout).
        # Fall through to HTTP probe instead of failing the task; strict mode
        # only escalates confirmed probe failures below.
        logger.warning(
            "Pre-eval hot path requested but controller/QMP manager is not wired; "
            "falling back to HTTP probe"
        )
        return False

    try:
        status = str(mgr.info_status())
        if "paused" in status:
            logger.warning(
                "Pre-eval hot path: QMP reports paused (%s), issuing cont",
                status.strip(),
            )
            mgr.cont_vm()
            time.sleep(0.2)
            status = str(mgr.info_status())
        if "running" not in status:
            raise RuntimeError(f"QMP status is not running: {status.strip()}")

        qga = getattr(controller, "_qga_client", None)
        if qga is None:
            if _env_flag("OSWORLD_QGA_HOT_PATH", False) or _env_flag(
                "OSWORLD_QGA_STRICT", False
            ):
                raise RuntimeError("QGA hot path requested but no QGA client is wired")
        else:
            qga.ping(timeout=2.0)

        content = _screendump_png(mgr)
        if not isinstance(content, (bytes, bytearray)) or not content:
            raise RuntimeError("QEMU screendump did not return screenshot bytes")

        if hasattr(controller, "close_connections"):
            controller.close_connections()
        logger.info(
            "Pre-eval VM probe OK via QMP%s + QEMU screendump",
            " + QGA" if qga is not None else "",
        )
        return True
    except Exception as e:
        logger.warning("Pre-eval hot-path probe failed: %s", e)
        if _pre_eval_hot_path_strict():
            raise RuntimeError(f"Pre-eval hot-path probe failed: {e}") from e
        return False


def _restart_guest_http_before_eval(controller) -> bool:
    ssh_ep = getattr(controller, "_vm_ssh_endpoint", None)
    if not ssh_ep:
        return False

    try:
        vm_ip, ssh_port = ssh_ep
        try:
            wait_s = float(os.getenv("OSWORLD_GUEST_SERVER_RESTART_WAIT_S", "5"))
        except ValueError:
            wait_s = 5.0

        close_connections = getattr(controller, "close_connections", None)
        if callable(close_connections):
            close_connections()

        from desktop_env.controllers.host_control import restart_guest_http_server

        restarted = restart_guest_http_server(
            vm_ip,
            int(ssh_port),
            context="pre-eval-vm-probe",
            wait_s=wait_s,
        )
        if restarted:
            logger.info("Pre-eval recovery: guest HTTP restart requested")
        return restarted
    except Exception as e:
        logger.debug("Pre-eval recovery: guest HTTP restart failed: %s", e)
        return False


def _try_network_recovery_before_eval(env):
    """Last-resort network recovery when the VM is unreachable before evaluation.

    Cannot use loadvm here — that would roll back to a previous snapshot and
    destroy the task's completed work.  Instead, try lighter-weight recovery:
    cont (if paused), NIC reset, restart the guest HTTP server when SSH is
    still reachable, and close stale HTTP connections.
    Returns True if the VM comes back.
    """
    controller = getattr(env, "controller", None)
    if controller is None:
        return False
    mgr = getattr(controller, "_qemu_snapshot_mgr", None)

    probe_base = _get_vm_probe_base(env)
    probe_url = probe_base.rstrip("/") + "/screenshot"

    # Step 1: check if VM is paused and resume it
    if mgr is not None:
        try:
            status = mgr.info_status()
            if "paused" in status:
                logger.warning(
                    "Pre-eval recovery: VM is paused (%s), issuing cont",
                    status.strip(),
                )
                mgr.cont_vm()
                time.sleep(1)
        except Exception as e:
            logger.warning("Pre-eval recovery: cont check failed: %s", e)

    # Step 2: NIC reset + close stale connections
    if mgr is not None:
        try:
            mgr.reset_guest_network()
            logger.info("Pre-eval recovery: NIC reset done")
        except Exception as e:
            logger.warning("Pre-eval recovery: NIC reset failed: %s", e)

    if hasattr(controller, "close_connections"):
        controller.close_connections()

    if _pre_eval_hot_path_ready(env):
        logger.info("Pre-eval recovery: VM accepted via QMP/QGA/QEMU hot path")
        return True

    # Step 3: if QMP/SSH are alive but Flask is wedged, restart the guest
    # control server before declaring the task unevaluable.
    if _restart_guest_http_before_eval(controller):
        try:
            resp = requests.get(probe_url, timeout=5)
            if resp.status_code == 200:
                logger.info(
                    "Pre-eval recovery: VM recovered after guest HTTP restart"
                )
                return True
        except Exception as e:
            logger.warning(
                "Pre-eval recovery: guest HTTP restart probe failed: %s", e
            )

    # Step 4: poll for recovery
    for i in range(15):
        time.sleep(2)
        try:
            resp = requests.get(probe_url, timeout=5)
            if resp.status_code == 200:
                logger.info(
                    "Pre-eval recovery: VM recovered after NIC reset (attempt %d)",
                    i + 1,
                )
                return True
        except Exception:
            pass

    logger.warning("Pre-eval recovery: VM still unreachable after cont + NIC reset")
    return False


def _wait_for_vm_before_evaluation(env, example):
    """Probe the VM before evaluation and return the base URL when reachable."""
    probe_base = _get_vm_probe_base(env)
    probe_url = probe_base.rstrip("/") + "/screenshot"
    last_error = None

    if _pre_eval_hot_path_ready(env):
        return probe_base

    for attempt in range(3):
        try:
            resp = requests.get(probe_url, timeout=15)
            logger.info(
                "Pre-eval VM probe OK (status=%s, attempt=%d)",
                resp.status_code,
                attempt + 1,
            )
            return probe_base
        except Exception as e:
            last_error = e
            logger.warning("Pre-eval VM probe attempt %d/3 failed: %s", attempt + 1, e)
            if attempt < 2:
                time.sleep(5)

    # All 3 probes failed — try NIC reset / cont recovery (no loadvm —
    # that would destroy the task's completed work).
    if _try_network_recovery_before_eval(env):
        return probe_base

    provider = getattr(env, "provider_name", None) or "unknown"
    host = "unknown"
    if provider == "singularity":
        host = getattr(
            getattr(env, "provider", None), "_remote_vm_host", None
        ) or os.environ.get("SINGULARITY_SSH_VM_HOST", "local")
    elif provider == "docker":
        host = "docker"

    # Guest RAM (inside the VM, via controller probe). If the live probe fails
    # (VM is unreachable), fall back to the last cached snapshot so we still
    # have a recent data point instead of <unavailable>.
    guest_mem_str = "<unavailable>"
    try:
        controller = getattr(env, "controller", None)
        if controller is not None and hasattr(controller, "get_guest_memory_snapshot"):
            snap = controller.get_guest_memory_snapshot("vm_unreachable_pre_eval")
            if snap:
                guest_mem_str = controller._guest_memory_summary(snap)
            else:
                cached = getattr(controller, "_last_guest_memory_snapshot", None)
                if isinstance(cached, dict):
                    ctx = cached.get("context") or "unknown"
                    guest_mem_str = (
                        f"{controller._guest_memory_summary(cached)} "
                        f"(stale, last snapshot from {ctx})"
                    )
    except Exception as e:
        guest_mem_str = f"<probe failed: {e}>"

    # Host pressure — user-scoped CPU/RAM/IO on the VM's REAL host.
    # For remote VMs this reads vmhost1, not the worker's cgroup on gpu-node10.
    host_mem_str = _sample_host_pressure(env) or "<unavailable>"

    raise RuntimeError(
        f"VM unreachable before evaluation for {example.get('id', 'unknown_task')} "
        f"(host: {host}): {last_error} | guest_ram: {guest_mem_str} | host_ram: {host_mem_str}"
    ) from last_error
