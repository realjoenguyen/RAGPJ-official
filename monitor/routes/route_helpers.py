"""Helper functions shared across route modules."""

import glob
import json
import os
import subprocess
import threading
import time
from typing import Optional
from urllib.parse import urlencode

from flask import url_for
from state import active_benchmark

# Re-export the low-level host probe helpers from their shared implementation;
# older route/tests imported them from route_helpers directly.
from host_probe import (
    _CLK_TCK,
    _SLURM_JOB_CGROUP_RE,
    _SLURM_JOB_CGROUP_ROOT,
    _USER_CPU_SAMPLE_CACHE,
    _find_user_slurm_job_ids,
    _read_diskstats,
    _read_host_mem_total_bytes,
    _read_int_file,
    _sample_disk_io_pressure,
    _sample_user_cpu_cores_cached as _sample_user_cpu_cores,
    _sum_user_cpu_ticks,
    _sum_user_dev_shm_bytes,
    _sum_user_rss_bytes,
    _sum_user_slurm_allocation_bytes,
    _sum_user_slurm_usage_bytes,
    probe_host_pressure,
)
from host_utils import _get_task_vm_host_label, _normalize_host_label
from task_data import TASK_CONFIG_BASE, load_task_list, get_task_info
from task_helpers import find_task_domain, task_config_bases


_DEFERRED_POST_TASK_NO_RESULT_TTL_SECONDS = 180
_DEFERRED_POST_TASK_RECORDING_TTL_SECONDS = 300

# Cache for _find_deferred_post_task_vms (full NFS scan — expensive)
_DEFERRED_VM_CACHE: dict = {}  # {results_path: (deferred_set, timestamp)}
_DEFERRED_VM_CACHE_TTL = 15  # seconds


def _read_task_vm_host(
    results_path: str,
    task_type: str,
    task_id: str,
    model_args: Optional[dict] = None,
) -> str:
    """Best-effort host label for one task's VM.

    Uses the smart resolver in ``host_utils`` which reads ``vm_host.txt`` first
    and falls back to inferring from run-level ``model_args`` hints (provider,
    current_server, singularity_hosts). This shrinks the "unknown" window during
    the ~60s VM-boot gap where the worker has marked the task active but
    ``vm_host.txt`` has not yet been written.
    """
    result_dir = os.path.join(results_path, task_type, task_id)
    label = _get_task_vm_host_label(result_dir, model_args=model_args)
    return label or "unknown"


def _count_active_vms_by_host(
    results_path: str,
    active_set: set,
    model_args: Optional[dict] = None,
) -> dict:
    """Count active VMs per host, inferring from model_args when vm_host.txt is missing."""
    counts: dict[str, int] = {}
    for task_type, task_id in active_set:
        host = _read_task_vm_host(
            results_path, task_type, task_id, model_args=model_args
        )
        counts[host] = counts.get(host, 0) + 1
    return counts


def _find_deferred_post_task_vms(
    results_path: str, active_set: set
) -> set[tuple[str, str]]:
    """Find overlap_post_task VMs still alive for deferred evaluation/recording.

    In overlap mode, a worker clears its `worker_*_task.json` as soon as the next
    task can start, but the previous task's VM may still be alive while deferred
    evaluation or recording is finishing. We approximate those VMs by looking for
    task dirs with very recent activity and incomplete post-task artifacts.

    Results are cached for 15s to avoid repeated full NFS scans within a single
    page load (this function is called 2x per /api/running-time-aggregate).
    """
    if not results_path or not os.path.isdir(results_path):
        return set()

    now = time.time()
    cached = _DEFERRED_VM_CACHE.get(results_path)
    if cached:
        deferred_set, cached_at = cached
        if (now - cached_at) < _DEFERRED_VM_CACHE_TTL:
            return deferred_set - active_set

    deferred: set[tuple[str, str]] = set()

    # Use os.scandir() instead of os.listdir() + os.path.isdir() to batch
    # NFS readdir + stat into a single call per directory level.
    try:
        type_entries = list(os.scandir(results_path))
    except OSError:
        return set()

    for type_entry in type_entries:
        if (
            not type_entry.is_dir()
            or type_entry.name.startswith(".")
            or type_entry.name == "__pycache__"
        ):
            continue
        task_type = type_entry.name
        try:
            task_entries = list(os.scandir(type_entry.path))
        except OSError:
            continue
        for task_entry in task_entries:
            if not task_entry.is_dir():
                continue
            task_id = task_entry.name
            task_key = (task_type, task_id)
            if task_key in active_set:
                continue

            task_dir = task_entry.path
            runtime_log_path = os.path.join(task_dir, "runtime.log")
            try:
                runtime_log_mtime = os.path.getmtime(runtime_log_path)
                runtime_log_age = now - runtime_log_mtime
            except OSError:
                continue

            # Skip early if runtime_log is older than the longest TTL
            if runtime_log_age > max(
                _DEFERRED_POST_TASK_NO_RESULT_TTL_SECONDS,
                _DEFERRED_POST_TASK_RECORDING_TTL_SECONDS,
            ):
                continue

            result_path = os.path.join(task_dir, "result.txt")

            if not os.path.isfile(result_path):
                if runtime_log_age <= _DEFERRED_POST_TASK_NO_RESULT_TTL_SECONDS:
                    deferred.add(task_key)
                continue

            if os.path.isfile(
                os.path.join(task_dir, "recording.mp4")
            ) or os.path.isfile(os.path.join(task_dir, "recording_unavailable.txt")):
                continue

            try:
                latest_post_task_touch = max(
                    runtime_log_mtime,
                    os.path.getmtime(result_path),
                )
            except OSError:
                latest_post_task_touch = runtime_log_mtime

            if (
                now - latest_post_task_touch
            ) <= _DEFERRED_POST_TASK_RECORDING_TTL_SECONDS:
                deferred.add(task_key)

    _DEFERRED_VM_CACHE[results_path] = (deferred, now)
    return deferred


def _get_monitor_host_info() -> dict:
    """Collect CPU/RAM/disk info for the host the monitor runs on.

    The shared probe prefers summed Slurm job cgroup memory.current for used
    RAM, which includes tmpfs-backed files such as /dev/shm. Outside Slurm it
    falls back to per-user RSS plus user-owned /dev/shm allocation.
    """
    return probe_host_pressure(
        wait_for_cpu_sample=False,
        prefer_slurm_cpuset=False,
        sample_disk_io=False,
    )


# ---------------------------------------------------------------------------
# Remote-host pressure probe (for hosts in --providers / --singularity_hosts)
# ---------------------------------------------------------------------------
#
# The monitor runs on ONE host but a run may schedule VMs across several
# (e.g. ``--singularity_hosts local:10 vmhost1:10``).  We show a
# ``monitor_host_info`` line for the monitor's own host already; this block
# lets us fetch the same shape of data from each extra host via SSH and
# expose it as ``extra_host_infos`` so the frontend can render one line
# per host.
#
# The probe script (monitor/monitor_host_probe.py) is self-contained and
# sits on the shared NFS path every HPC node sees, so we can invoke it
# remotely with ``ssh <host> python3 <shared-path>`` — no file deploy.
#
# Sampling over SSH is slow (~1s per host for the two /proc deltas), so we
# refresh in a background thread and serve the last cached value from the
# request path.

_MONITOR_HOST_PROBE_SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "monitor_host_probe.py",
)
_REMOTE_HOST_INFO_CACHE: dict = {}  # {host: (info_dict, ts)}
_REMOTE_HOST_INFO_TTL_S = 30
_REMOTE_HOST_INFO_STALE_S = 120
_REMOTE_HOST_INFO_LOCK = threading.Lock()
_REMOTE_HOST_INFO_INFLIGHT: set = set()  # hosts with an in-progress refresh
_REMOTE_HOST_SSH_OPTIONS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ServerAliveInterval=30",
]


def _sample_remote_host_info_blocking(host: str) -> Optional[dict]:
    """Run the probe on ``host`` via SSH and return its parsed JSON."""
    try:
        proc = subprocess.run(
            [
                "ssh",
                *_REMOTE_HOST_SSH_OPTIONS,
                host,
                "python3",
                _MONITOR_HOST_PROBE_SCRIPT,
            ],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=20,
        )
    except Exception:
        return None
    raw = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
    if not raw:
        return None
    try:
        return json.loads(raw.splitlines()[-1])
    except (ValueError, IndexError):
        return None


def _refresh_remote_host_info_async(host: str) -> None:
    """Kick off a background SSH probe for ``host`` if one isn't running."""
    with _REMOTE_HOST_INFO_LOCK:
        if host in _REMOTE_HOST_INFO_INFLIGHT:
            return
        _REMOTE_HOST_INFO_INFLIGHT.add(host)

    def _run():
        try:
            info = _sample_remote_host_info_blocking(host)
            now = time.time()
            with _REMOTE_HOST_INFO_LOCK:
                if info is not None:
                    _REMOTE_HOST_INFO_CACHE[host] = (info, now)
        finally:
            with _REMOTE_HOST_INFO_LOCK:
                _REMOTE_HOST_INFO_INFLIGHT.discard(host)

    threading.Thread(
        target=_run,
        name=f"remote-host-probe-{host}",
        daemon=True,
    ).start()


def _get_cached_remote_host_info(host: str) -> Optional[dict]:
    """Return cached info for ``host``; trigger a background refresh if stale.

    Returns None only when we've never successfully probed this host.  Stale
    but non-None values are still returned so the UI has something to show
    while the refresh runs.
    """
    now = time.time()
    with _REMOTE_HOST_INFO_LOCK:
        cached = _REMOTE_HOST_INFO_CACHE.get(host)

    if cached is None:
        _refresh_remote_host_info_async(host)
        return None

    info, ts = cached
    age = now - ts
    if age >= _REMOTE_HOST_INFO_TTL_S:
        _refresh_remote_host_info_async(host)
    if age >= _REMOTE_HOST_INFO_STALE_S:
        # Mark the data visibly stale so the frontend can dim/flag it.
        return {**info, "stale_age_s": round(age, 1)}
    return info


def _parse_extra_hosts_from_model_args(
    model_args: Optional[dict], monitor_hostname: Optional[str]
) -> list[str]:
    """Extract the list of remote hosts declared by a run's provider spec.

    Pulls hosts from ``singularity_hosts`` / ``_worker_singularity_hosts``
    (both shapes the ``--providers`` / ``--singularity_hosts`` CLI flags
    write into model_args), resolves the ``local`` / ``localhost`` aliases
    against ``current_server``, and removes the monitor's own hostname
    (already covered by ``monitor_host_info``).
    """
    if not isinstance(model_args, dict):
        return []

    current_server = _normalize_host_label(
        model_args.get("current_server") or model_args.get("server")
    )

    hosts: set[str] = set()
    for field in ("singularity_hosts", "_worker_singularity_hosts"):
        raw = model_args.get(field)
        if not isinstance(raw, list):
            continue
        for spec in raw:
            raw_host = str(spec).split(":", 1)[0].strip()
            normalized = _normalize_host_label(raw_host)
            if not normalized:
                continue
            if normalized.lower() in {"local", "localhost"}:
                if current_server:
                    hosts.add(current_server)
                continue
            hosts.add(normalized)

    monitor_host = _normalize_host_label(monitor_hostname) if monitor_hostname else None
    if monitor_host:
        hosts.discard(monitor_host)

    return sorted(hosts)


def _parse_extra_hosts_from_active_vm_by_host(
    active_vm_by_host: Optional[dict],
    model_args: Optional[dict],
    monitor_hostname: Optional[str],
) -> list[str]:
    """Extract probeable remote hosts from the live active-VM host counts."""
    if not isinstance(active_vm_by_host, dict):
        return []

    current_server = None
    if isinstance(model_args, dict):
        current_server = _normalize_host_label(
            model_args.get("current_server") or model_args.get("server")
        )

    monitor_host = _normalize_host_label(monitor_hostname) if monitor_hostname else None
    hosts: set[str] = set()
    for raw_host, raw_count in active_vm_by_host.items():
        try:
            if int(raw_count) <= 0:
                continue
        except (TypeError, ValueError):
            continue

        normalized = _normalize_host_label(str(raw_host))
        if not normalized:
            continue
        lowered = normalized.lower()
        if lowered in {"docker", "127.0.0.1", "::1"}:
            continue
        if lowered in {"local", "localhost"}:
            if not current_server:
                continue
            normalized = current_server
            lowered = normalized.lower()
        if monitor_host and normalized == monitor_host:
            continue
        if lowered in {"docker", "127.0.0.1", "::1"}:
            continue
        hosts.add(normalized)

    return sorted(hosts)


def _get_extra_host_infos(
    model_args: Optional[dict],
    monitor_host_info: Optional[dict],
    active_vm_by_host: Optional[dict] = None,
) -> list[dict]:
    """Build the extra_host_infos payload for the aggregate endpoint."""
    monitor_hostname = (
        (monitor_host_info or {}).get("hostname") if monitor_host_info else None
    )
    hosts = _parse_extra_hosts_from_model_args(model_args, monitor_hostname)
    for host in _parse_extra_hosts_from_active_vm_by_host(
        active_vm_by_host,
        model_args,
        monitor_hostname,
    ):
        if host not in hosts:
            hosts.append(host)
    if not hosts:
        return []

    out: list[dict] = []
    for host in hosts:
        info = _get_cached_remote_host_info(host)
        if info is None:
            # Placeholder so the frontend can still show "host@vmhost1: probing…"
            out.append({"host": host, "pending": True})
            continue
        entry = dict(info)
        entry["host"] = host
        out.append(entry)
    return out


def _read_autoscaler_state(results_path: str) -> dict:
    """Read vLLM autoscaler state from autoscaler_state.json if it exists."""
    import json

    path = os.path.join(results_path, "autoscaler_state.json")
    try:
        if os.path.isfile(path):
            with open(path, "r") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def _frontend_asset_version(app) -> str:
    """Return a cache-busting version for homepage static assets."""
    static_root = app.static_folder or os.path.join(app.root_path, "static")
    if not os.path.isabs(static_root):
        static_root = os.path.join(app.root_path, static_root)
    template_root = app.template_folder or "templates"
    if not os.path.isabs(template_root):
        template_root = os.path.join(app.root_path, template_root)
    candidate_paths = (
        glob.glob(os.path.join(static_root, "*.js"))
        + glob.glob(os.path.join(static_root, "*.css"))
        + [os.path.join(template_root, "index.html")]
    )
    newest_mtime_ns = 0
    for path in candidate_paths:
        try:
            newest_mtime_ns = max(newest_mtime_ns, os.stat(path).st_mtime_ns)
        except OSError:
            continue
    return str(newest_mtime_ns or time.time_ns())


def _build_task_detail_url(
    task_type: str,
    task_id: str,
    action_space: str,
    observation_type: str,
    model_name: str,
    run_id: Optional[str],
    task_filter: str,
    no_googledrive: bool = True,
) -> str:
    """Build detail-page URL with existing query params and instruction anchor."""
    query_params = {
        "action_space": action_space,
        "observation_type": observation_type,
        "model_name": model_name,
    }
    if run_id:
        query_params["run_id"] = run_id
    if task_filter and task_filter != "all":
        query_params["filter"] = task_filter
    if no_googledrive is False:
        query_params["no_googledrive"] = "0"
    query_params["dataset"] = active_benchmark()
    base_url = url_for("task_detail", task_type=task_type, task_id=task_id)
    return f"{base_url}?{urlencode(query_params)}#nav-instruction"


def _resolve_task_id_prefix(
    prefix: str,
    task_list: Optional[dict] = None,
) -> Optional[str]:
    """Expand a partial task ID prefix to the full UUID.

    Returns the full task_id if exactly one match is found, otherwise None.
    """
    if not prefix:
        return None
    source = task_list if isinstance(task_list, dict) else load_task_list()
    matches: list[str] = []
    for ids in source.values():
        if isinstance(ids, list):
            for tid in ids:
                if tid.startswith(prefix):
                    if tid not in matches:
                        matches.append(tid)
    if len(matches) == 1:
        return matches[0]
    # Fallback: search examples dir for prefix match.
    if not matches:
        for base in task_config_bases(TASK_CONFIG_BASE):
            examples = os.path.join(base, "examples")
            if not os.path.isdir(examples):
                continue
            for candidate_type in os.listdir(examples):
                type_dir = os.path.join(examples, candidate_type)
                if not os.path.isdir(type_dir):
                    continue
                for fname in os.listdir(type_dir):
                    if fname.startswith(prefix) and fname.endswith(".json"):
                        full_id = fname[: -len(".json")]
                        if full_id not in matches:
                            matches.append(full_id)
    if len(matches) == 1:
        return matches[0]
    return None


def _resolve_task_type_for_task_id(
    task_id: str,
    preferred_task_type: Optional[str] = None,
    task_list: Optional[dict] = None,
) -> Optional[str]:
    """Best-effort task_type resolution for a bare task_id."""
    if not task_id:
        return None

    # Fast path: keep current type if it already has this task id.
    if preferred_task_type and get_task_info(preferred_task_type, task_id):
        return preferred_task_type

    candidates: list[str] = []
    source_task_list = task_list if isinstance(task_list, dict) else load_task_list()
    for candidate_type, ids in source_task_list.items():
        if isinstance(ids, list) and task_id in ids:
            candidates.append(candidate_type)

    # Fallback: search examples dir directly in case task_list is stale/filtered.
    if not candidates:
        candidate_type = find_task_domain(task_id, TASK_CONFIG_BASE)
        if candidate_type:
            candidates.append(candidate_type)

    if not candidates:
        return preferred_task_type
    if preferred_task_type in candidates:
        return preferred_task_type
    return candidates[0]
