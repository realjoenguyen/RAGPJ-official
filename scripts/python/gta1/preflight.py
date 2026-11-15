from __future__ import annotations

import argparse
import json
import logging
import math
import os
import psutil
import shlex
import subprocess
import sys
import time
import urllib.request
from typing import Optional

# VM overcommit ratios — adjust these to control how many VMs fit per host.
# Total: max_vms = floor(VM_OVERCOMMIT_RATIO * host_cores / VM_CPU_CORES_PER_VM)
# Launch: max concurrent boots = floor(VM_LAUNCH_OVERCOMMIT_RATIO * host_cores / VM_CPU_CORES_PER_VM)
VM_OVERCOMMIT_RATIO = float(os.environ.get("VM_OVERCOMMIT_RATIO", "4.0"))
VM_LAUNCH_OVERCOMMIT_RATIO = float(os.environ.get("VM_LAUNCH_OVERCOMMIT_RATIO", "1.5"))
# Host-cap weight of one QEMU, read from its environ. A --parallel_rollout run
# sets it to 1 + candidates so its base VM reserves the candidates' room before
# they launch; the candidates launch with 0. Unset counts as 1.
VM_WEIGHT_ENV = "OSWORLD_VM_WEIGHT"
VM_CPU_CORES_PER_VM = max(1, int(os.environ.get("CPU_CORES", "2")))


def _vm_cpu_cores_per_vm() -> int:
    try:
        return max(1, int(os.environ.get("CPU_CORES", str(VM_CPU_CORES_PER_VM))))
    except (TypeError, ValueError):
        return VM_CPU_CORES_PER_VM


def resolve_path_to_vm_for_worker(args: argparse.Namespace, worker_index: int) -> None:
    """No-op. Previously used by debug_parallel (removed)."""
    return


def check_ssh_host_reachable(
    ssh_target: str,
    connect_timeout_sec: int = 5,
    timeout_sec: int = 10,
) -> tuple[bool, str]:
    """Best-effort SSH reachability check used to retire dead remote hosts."""
    if not ssh_target:
        return True, ""
    try:
        probe = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                f"ConnectTimeout={connect_timeout_sec}",
                "-o",
                "ConnectionAttempts=1",
                "-o",
                "ServerAliveInterval=2",
                "-o",
                "ServerAliveCountMax=2",
                ssh_target,
                "true",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        return False, f"ssh probe timed out after {timeout_sec}s"
    except OSError as exc:
        return False, str(exc)

    if probe.returncode == 0:
        return True, ""

    detail = (
        probe.stderr or probe.stdout or f"ssh returned {probe.returncode}"
    ).strip()
    return False, detail


def get_worker_singularity_host(
    args: argparse.Namespace, worker_index: int
) -> Optional[str]:
    """Return the singularity host assigned to this worker, if known."""
    worker_hosts = getattr(args, "_worker_singularity_hosts", None)
    if worker_hosts and 0 <= worker_index < len(worker_hosts):
        host = (worker_hosts[worker_index] or "").strip().lower()
        if host:
            return host

    host = (
        os.environ.get("SINGULARITY_SSH_VM_HOST")
        or os.environ.get("SINGULARITY_REMOTE_HOST")
        or ""
    ).strip()
    if not host:
        return None
    host = host.lower()
    if host in ("localhost", "127.0.0.1"):
        return "local"
    return host


def is_singularity_host_reachable(host: Optional[str]) -> tuple[bool, str]:
    """Return whether the singularity execution host is reachable right now."""
    normalized = (host or "").strip().lower()
    if not normalized or normalized in ("local", "localhost", "127.0.0.1"):
        return True, ""
    return check_ssh_host_reachable(normalized)


def docker_min_available_ram_bytes() -> int:
    """Minimum free RAM required before launching another Docker VM."""
    try:
        min_mb = max(
            0, int(float(os.environ.get("DOCKER_MIN_AVAILABLE_RAM_MB", "2048")))
        )
    except (TypeError, ValueError):
        min_mb = 2048
    return min_mb * 1024 * 1024


def format_ram_bytes(num_bytes: Optional[int]) -> str:
    if num_bytes is None:
        return "unknown"
    return f"{num_bytes / (1024**3):.2f} GiB"


def docker_host_ssh_target() -> Optional[str]:
    target = (os.environ.get("DOCKER_SSH_HOST") or "").strip()
    if target:
        return target

    docker_host = (os.environ.get("DOCKER_HOST") or "").strip()
    if docker_host.startswith("ssh://"):
        target = docker_host[len("ssh://") :].split("/", 1)[0]
        if target:
            return target.rsplit(":", 1)[0] if ":" in target else target

    remote_host = (os.environ.get("DOCKER_REMOTE_HOST") or "").strip()
    if remote_host and remote_host.lower() not in {"localhost", "127.0.0.1", "::1"}:
        return remote_host

    if docker_host.lower().startswith("tcp://"):
        endpoint = docker_host[6:].split("/", 1)[0]
        host = endpoint.rsplit(":", 1)[0] if ":" in endpoint else endpoint
        if host and host.lower() not in {"localhost", "127.0.0.1", "::1"}:
            return host
    return None


def docker_local_kvm_status() -> tuple[bool, str]:
    """Return whether the local Docker host can plausibly expose /dev/kvm.

    Docker only needs the daemon host to have /dev/kvm. The invoking user does
    not necessarily need direct write access to the device node because the
    daemon performs device passthrough and the container runs as root.
    """
    if not os.path.exists("/dev/kvm"):
        return False, "/dev/kvm not found on local Docker host"
    if not os.access("/dev/kvm", os.W_OK):
        return (
            True,
            "Local /dev/kvm exists but is not writable by the current user; "
            "allowing Docker daemon to attempt passthrough.",
        )
    return True, ""


def docker_remote_kvm_status(
    ssh_target: str,
    connect_timeout_sec: int = 10,
    timeout_sec: int = 15,
) -> tuple[bool, str]:
    """Return whether the remote Docker host can plausibly expose /dev/kvm.

    For Docker-over-SSH, the SSH login user may not be in the host's `kvm`
    group even though the Docker daemon can still pass /dev/kvm into the
    container. We therefore require that /dev/kvm exists, but treat
    non-writability by the SSH user as a warning instead of a hard failure.
    """
    if not ssh_target:
        return False, "missing Docker SSH target"
    try:
        probe = subprocess.run(
            [
                "ssh",
                "-o",
                f"ConnectTimeout={connect_timeout_sec}",
                "-o",
                "BatchMode=yes",
                ssh_target,
                (
                    "if test -e /dev/kvm; then "
                    "if test -w /dev/kvm; then "
                    "printf present_writable; "
                    "else printf present_not_writable; "
                    "fi; "
                    "else printf missing; "
                    "fi"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        return False, "ssh probe timed out while checking /dev/kvm"
    except OSError as exc:
        return False, str(exc)

    if probe.returncode != 0:
        detail = (
            probe.stderr or probe.stdout or f"ssh returned {probe.returncode}"
        ).strip()
        return False, detail

    status = (probe.stdout or "").strip()
    if status == "present_writable":
        return True, ""
    if status == "present_not_writable":
        return (
            True,
            "Remote /dev/kvm exists but is not writable by the SSH user; "
            "allowing Docker daemon to attempt passthrough.",
        )
    if status == "missing":
        return False, "remote /dev/kvm not found on Docker host"
    return False, f"unexpected Docker KVM probe output: {status or '<empty>'}"


def docker_host_available_ram_bytes() -> tuple[Optional[int], str]:
    """Best-effort available RAM probe for the Docker daemon host."""
    ssh_target = docker_host_ssh_target()
    if ssh_target:
        try:
            probe = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=10",
                    ssh_target,
                    "awk '/MemAvailable:/ {print $2 * 1024; exit}' /proc/meminfo",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except subprocess.TimeoutExpired:
            return None, "ssh probe timed out while checking Docker host RAM"
        except OSError as exc:
            return None, str(exc)

        if probe.returncode == 0:
            try:
                available = int(float((probe.stdout or "").strip()))
                if available >= 0:
                    return available, ""
            except (TypeError, ValueError):
                pass
        detail = (
            probe.stderr or probe.stdout or f"ssh returned {probe.returncode}"
        ).strip()
        return None, detail or "could not parse Docker host available RAM"

    try:
        return int(psutil.virtual_memory().available), ""
    except Exception as exc:
        return None, str(exc)


def docker_host_has_enough_available_ram() -> tuple[bool, Optional[int], int, str]:
    threshold = docker_min_available_ram_bytes()
    available, detail = docker_host_available_ram_bytes()
    if available is None:
        return True, None, threshold, detail
    return available >= threshold, available, threshold, detail


_MEMORY_UNITS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
}


def _parse_memory_bytes(raw: str | None, *, default_unit: str = "g") -> Optional[int]:
    value = (raw or "").strip()
    if not value:
        return None

    number = []
    unit = []
    for char in value:
        if char.isdigit() or char == ".":
            if unit:
                return None
            number.append(char)
        elif not char.isspace():
            unit.append(char.lower())

    if not number:
        return None
    suffix = "".join(unit) or default_unit.lower()
    multiplier = _MEMORY_UNITS.get(suffix)
    if multiplier is None:
        return None
    try:
        parsed = int(float("".join(number)) * multiplier)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def docker_per_vm_memory_budget_bytes() -> int:
    """Memory budget used to estimate how many Docker VM slots fit.

    Defaults to RAM_SIZE plus 0.5 GiB of container/QEMU overhead, matching the
    Docker provider's memory-limit intent. Override with
    DOCKER_PER_VM_RAM_GB or DOCKER_VM_RAM_BUDGET_GB when a host needs a more
    conservative budget.
    """
    explicit = (
        os.environ.get("DOCKER_PER_VM_RAM_GB")
        or os.environ.get("DOCKER_VM_RAM_BUDGET_GB")
        or os.environ.get("DOCKER_PER_VM_RAM_BUDGET_GB")
    )
    parsed = _parse_memory_bytes(explicit, default_unit="g")
    if parsed is not None:
        return parsed

    ram_bytes = _parse_memory_bytes(
        os.environ.get("RAM_SIZE", "4G"),
        default_unit="g",
    )
    if ram_bytes is None:
        ram_bytes = 4 * 1024**3

    overhead_bytes = _parse_memory_bytes(
        os.environ.get("DOCKER_VM_OVERHEAD_GB", "0.5"),
        default_unit="g",
    )
    if overhead_bytes is None:
        overhead_bytes = int(0.5 * 1024**3)
    return max(1, ram_bytes + max(0, overhead_bytes))


def docker_host_available_memory_slots() -> tuple[
    Optional[int], Optional[int], int, str
]:
    """Return Docker launch slots that fit in current host MemAvailable."""
    available, detail = docker_host_available_ram_bytes()
    budget = docker_per_vm_memory_budget_bytes()
    if available is None:
        return None, None, budget, detail
    return max(0, available // budget), available, budget, detail


def _per_run_vm_count_enabled() -> bool:
    """Whether to scope the QEMU VM count to the current run session.

    On by default: each run's ``--providers local:N`` cap then counts only its
    own VMs, so concurrent runs on the same host don't count against each
    other's caps (no shared/global host ceiling). Set
    ``OSWORLD_PER_RUN_VM_COUNT=0`` to restore the legacy host-wide count.
    """
    return os.environ.get("OSWORLD_PER_RUN_VM_COUNT", "1").strip().lower() not in (
        "0",
        "n",
        "no",
        "false",
        "off",
    )


def _qemu_vm_count_shell(session_id: Optional[str]) -> str:
    """Shell snippet that prints the weighted count of this user's QEMU VMs.

    Each ``qemu-system`` process counts as its ``OSWORLD_VM_WEIGHT`` environ
    value (default 1): a ``--parallel_rollout`` base VM carries its candidates'
    weight up front and the candidates carry 0, see ``VM_WEIGHT_ENV``.
    When *session_id* is set, only VMs whose ``/proc/<pid>/environ`` carries
    ``OSWORLD_RUN_SESSION_ID=<session_id>`` are counted (per-run scoping, same
    matching used by ``scripts/terminate_run_vms.sh``); otherwise every
    ``qemu-system`` process owned by the user is counted (host-wide).
    """
    awk_prog = (
        '$1=="P"{seen[$2]=1; next} '
        '{i=index($0,":"); split(substr($0,1,i-1),f,"/"); kv=substr($0,i+1); '
        f'if (index(kv,"{VM_WEIGHT_ENV}=")==1) {{v=substr(kv,{len(VM_WEIGHT_ENV) + 2}); '
        'w[f[3]]=(v ~ /^[0-9]+$/ ? v+0 : 1)} '
        'else if (index(kv,"OSWORLD_RUN_SESSION_ID=")==1) s[f[3]]=substr(kv,24)} '
        'END{n=0; for (p in seen) if (sid=="" || s[p]==sid) '
        'n+=(p in w ? w[p] : 1); print n}'
    )
    return (
        'pids=$(pgrep -u "$(id -un)" -f "^qemu-system" 2>/dev/null); n=0; '
        'if [ -n "$pids" ]; then n=$({ for p in $pids; do echo "P $p"; done; '
        f"grep -azH -e '^{VM_WEIGHT_ENV}=' -e '^OSWORLD_RUN_SESSION_ID=' "
        '$(for p in $pids; do printf "/proc/%s/environ " "$p"; done) '
        "2>/dev/null | tr '\\0' '\\n'; } | "
        f"awk -v sid={shlex.quote(session_id or '')} {shlex.quote(awk_prog)}); fi; "
        'echo "${n:-0}"'
    )


def singularity_host_running_vm_count(
    host: Optional[str], *, session_scoped: Optional[bool] = None
) -> Optional[int]:
    """Return the number of QEMU VMs currently running on a singularity host.

    Scoped to the current run session (``OSWORLD_RUN_SESSION_ID``) by default so
    that concurrent runs on the same host each enforce their own ``local:N`` cap
    independently. The host-wide pressure gate remains the shared safety
    backstop against oversubscription.
    """
    normalized = (host or "").strip().lower()
    is_local = not normalized or normalized in ("local", "localhost", "127.0.0.1")
    session_id = ""
    if session_scoped is None:
        session_scoped = _per_run_vm_count_enabled()
    if session_scoped:
        session_id = (os.environ.get("OSWORLD_RUN_SESSION_ID") or "").strip()
    cmd = _qemu_vm_count_shell(session_id)
    try:
        if is_local:
            result = subprocess.run(
                ["bash", "-c", cmd],
                capture_output=True,
                text=True,
                timeout=10,
            )
        else:
            result = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=5",
                    normalized,
                    # The login shell may be zsh, which does not word-split $pids.
                    f"bash -c {shlex.quote(cmd)}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        if result.returncode == 0:
            return int(result.stdout.strip())
    except Exception:
        pass
    return None


def singularity_host_running_vm_count_hostwide(host: Optional[str]) -> Optional[int]:
    """Return the host-wide QEMU count, ignoring per-run session scoping."""
    return singularity_host_running_vm_count(host, session_scoped=False)


def _singularity_host_nproc(host: Optional[str]) -> Optional[int]:
    """Return the number of CPU cores on a singularity host (local or remote)."""
    normalized = (host or "").strip().lower()
    is_local = not normalized or normalized in ("local", "localhost", "127.0.0.1")
    try:
        if is_local:
            cores_str = os.environ.get("SLURM_CPUS_ON_NODE") or os.environ.get(
                "SLURM_JOB_CPUS_PER_NODE"
            )
            # Fallback: query squeue when SSH'd into Slurm node (no env vars)
            if not cores_str:
                try:
                    import socket

                    hostname_short = socket.gethostname().split(".")[0]
                    user = os.environ.get("USER") or os.getlogin()
                    sq = subprocess.run(
                        [
                            "squeue",
                            "-w",
                            hostname_short,
                            "-u",
                            user,
                            "-o",
                            "%c",
                            "--noheader",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    if sq.returncode == 0 and sq.stdout.strip():
                        cores_str = sq.stdout.strip().splitlines()[0]
                except Exception:
                    pass
            if not cores_str:
                # Not `nproc`: it honors OMP_NUM_THREADS, which run_gta.sh sets
                # to 1, and that capped VM boots on vmhost1/vmhost2 at one at a time.
                cores_str = str(len(os.sched_getaffinity(0)))
        else:
            result = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=5",
                    normalized,
                    "nproc",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            cores_str = result.stdout.strip() if result.returncode == 0 else None
        if cores_str:
            # Remove Slurm's (xN) suffix
            cores_str = cores_str.split("(")[0]
            return int(cores_str)
    except Exception:
        pass
    return None


def singularity_host_max_vms(host: Optional[str]) -> int:
    """Maximum concurrent VMs on a singularity host.

    Formula: floor(VM_OVERCOMMIT_RATIO * cores / VM_CPU_CORES_PER_VM).
    """
    cores = _singularity_host_nproc(host)
    if cores is not None:
        return max(1, math.floor(VM_OVERCOMMIT_RATIO * cores / _vm_cpu_cores_per_vm()))
    return 15  # safe default


def singularity_host_max_launching(host: Optional[str]) -> int:
    """Max VMs that can boot simultaneously on a singularity host.

    Formula: floor(VM_LAUNCH_OVERCOMMIT_RATIO * cores / VM_CPU_CORES_PER_VM).
    """
    cores = _singularity_host_nproc(host)
    if cores is not None:
        return max(
            1,
            math.floor(VM_LAUNCH_OVERCOMMIT_RATIO * cores / _vm_cpu_cores_per_vm()),
        )
    return 10  # safe default


def docker_host_running_container_count() -> Optional[int]:
    """Return the number of osworld docker containers currently running on the Docker host."""
    ssh_target = docker_host_ssh_target()
    cmd = 'docker ps -q -f "ancestor=happysixd/osworld-docker" | wc -l'
    try:
        if ssh_target:
            result = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=5",
                    ssh_target,
                    cmd,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        else:
            result = subprocess.run(
                ["bash", "-c", cmd],
                capture_output=True,
                text=True,
                timeout=10,
            )
        if result.returncode == 0:
            return int(result.stdout.strip())
    except Exception:
        pass
    return None


def docker_host_max_containers() -> int:
    """Configured Docker container count used for status display."""
    try:
        return max(1, int(os.environ.get("DOCKER_MAX_NUM_ENVS", "10")))
    except (TypeError, ValueError):
        return 10


def _normalize_vllm_base_url(base_url: str) -> str:
    clean = (base_url or "").strip().rstrip("/")
    if clean.endswith("/chat/completions"):
        clean = clean[: -len("/chat/completions")]
    return clean


def _vllm_models_url(base_url: str) -> str:
    return _normalize_vllm_base_url(base_url) + "/models"


def _vllm_chat_url(base_url: str) -> str:
    return _normalize_vllm_base_url(base_url) + "/chat/completions"


def _vllm_authorization_headers(api_key: str | None = None) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key and api_key not in {"EMPTY", "dummy-key"}:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def query_vllm_models(
    base_url: str, timeout_sec: float = 10, api_key: str | None = None
) -> tuple[bool, str, str]:
    """Check GET /models and return (ok, model_id, detail)."""
    if not base_url or not base_url.strip():
        return False, "", "base URL is empty"
    url = _vllm_models_url(base_url)
    try:
        req = urllib.request.Request(url, headers=_vllm_authorization_headers(api_key))
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            if resp.status != 200:
                return False, "", f"GET /models returned HTTP {resp.status}"
            data = json.loads(resp.read())
            models = data.get("data") or []
            if not models:
                return False, "", "GET /models returned no models"
            model = str(models[0].get("id") or "").strip()
            if not model:
                return False, "", "GET /models returned a model without id"
            return True, model, ""
    except Exception as exc:
        return False, "", f"GET /models failed: {exc}"


def check_vllm_reachable(base_url: str, timeout_sec: float = 10) -> bool:
    """Check if a vLLM server responds at GET /models."""
    ok, _model, _detail = query_vllm_models(base_url, timeout_sec=timeout_sec)
    return ok


def check_vllm_chat_completion(
    base_url: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
    timeout_sec: float = 30,
    busy_wait_sec: float | None = None,
) -> tuple[bool, str]:
    """Check that POST /chat/completions can generate a tiny response.

    busy_wait_sec bounds the retries on timeouts (default
    GTA1_VLLM_PREFLIGHT_CHAT_WAIT); 0 makes a single attempt.
    """
    if not model:
        ok, model, detail = query_vllm_models(
            base_url, timeout_sec=min(timeout_sec, 10)
        )
        if not ok:
            return False, detail
    payload = {
        "model": model,
        "messages": [
            {"role": "user", "content": "Reply with OK."},
        ],
        "max_tokens": 4,
        "temperature": 0,
        "n": 1,
    }
    req = urllib.request.Request(
        _vllm_chat_url(base_url),
        data=json.dumps(payload).encode("utf-8"),
        headers=_vllm_authorization_headers(api_key),
        method="POST",
    )
    # A timeout means the server is busy, not broken: another run on the same
    # server can queue thousands of requests. Keep asking until the wait budget
    # runs out instead of failing the launch, which makes a batch skip to its
    # next command (and fail that one the same way).
    if busy_wait_sec is None:
        busy_wait_sec = float(os.environ.get("GTA1_VLLM_PREFLIGHT_CHAT_WAIT", "1800"))
    deadline = time.monotonic() + busy_wait_sec
    while True:
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                body = resp.read()
                if resp.status != 200:
                    return False, f"POST /chat/completions returned HTTP {resp.status}"
            data = json.loads(body)
            choices = data.get("choices") or []
            if not choices:
                return False, "POST /chat/completions returned no choices"
            message = choices[0].get("message") or {}
            content = message.get("content")
            if content is None:
                return False, "POST /chat/completions choice had no message content"
            return True, ""
        except Exception as exc:
            timed_out = isinstance(exc, TimeoutError) or isinstance(
                getattr(exc, "reason", None), TimeoutError
            )
            # Don't start a retry that would outlast the wait budget.
            if not timed_out or time.monotonic() + timeout_sec > deadline:
                return False, f"POST /chat/completions failed: {exc}"
            logging.getLogger(__name__).warning(
                "vLLM at %s is busy (generation preflight timed out); retrying.",
                base_url,
            )


def _planner_preflight_model(args: argparse.Namespace, discovered_model: str) -> str:
    planner_model = str(getattr(args, "planner_model", "") or "").strip()
    if getattr(args, "deepinfra", False) and planner_model:
        return planner_model
    if "/" in planner_model:
        return planner_model
    return discovered_model


def _judge_preflight_model(args: argparse.Namespace, discovered_model: str) -> str:
    judge_model = str(getattr(args, "judge_model", "") or "").strip()
    if getattr(args, "deepinfra", False) and judge_model:
        return judge_model
    if "/" in judge_model:
        return judge_model
    return discovered_model


def vllm_waits_in_workers() -> bool:
    """GTA1_VLLM_WAIT_IN_WORKERS=1: VMs boot while the vLLM servers start.

    A remote-GPU launcher sets it and exports the served model
    names; workers then wait for the servers after booting their first VM
    (wait_for_vllm_in_worker) instead of the launch checks waiting before it.
    """
    return os.environ.get("GTA1_VLLM_WAIT_IN_WORKERS", "0") == "1"


def _preflight_chat_enabled() -> bool:
    return os.environ.get("GTA1_VLLM_PREFLIGHT_CHAT", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def wait_for_vllm_in_worker(
    args: argparse.Namespace, logger: logging.Logger
) -> None:
    """Block until every vLLM server this worker calls is ready.

    Ready means GET /models answers (vLLM opens its HTTP port once the engine
    is up) and, for policy and judge, a tiny chat completion with the model
    the requests will use generates, the same checks
    validate_vllm_urls_before_vm runs (GTA1_VLLM_PREFLIGHT_CHAT=0 skips the
    chat). Raises at once when a required URL is unset, after
    GTA1_VLLM_WORKER_WAIT_SEC (600) while a server does not answer /models
    (still loading or its job died), or after GTA1_VLLM_PREFLIGHT_CHAT_WAIT
    (1800) while every server answers /models but one is too busy to
    generate (another batch sharing it), as the launch check waits.
    """
    if not vllm_waits_in_workers():
        return
    # (role, url, api key, chat probe model picker or None). Strict replay
    # calls neither policy nor grounding, like run_gta.sh which skips their
    # waits then.
    servers = []
    strict_replay = getattr(args, "reuse_actions_from", None) and not getattr(
        args, "reuse_actions_allow_live_fallback", False
    )
    if not strict_replay:
        servers.append(
            (
                "grounding",
                os.environ.get("GTA1_SERVICE_URL", "http://localhost:8001/v1"),
                os.environ.get("GTA1_API_KEY"),
                None,
            )
        )
        if getattr(args, "use_vllm_planner", False):
            servers.append(
                (
                    "planner",
                    getattr(args, "vllm_planner_base_url", None)
                    or os.environ.get("VLLM_PLANNER_BASE_URL"),
                    getattr(args, "vllm_planner_api_key", None)
                    or os.environ.get("VLLM_PLANNER_API_KEY"),
                    _planner_preflight_model,
                )
            )
    if getattr(args, "judge_seperate_vllm", False):
        servers.append(
            (
                "judge",
                getattr(args, "vllm_judge_base_url", None)
                or os.environ.get("VLLM_JUDGE_BASE_URL"),
                getattr(args, "vllm_judge_api_key", None)
                or os.environ.get("VLLM_JUDGE_API_KEY"),
                _judge_preflight_model,
            )
        )
    missing = [role for role, url, _key, _pick in servers if not (url or "").strip()]
    if missing:
        raise RuntimeError(f"vLLM {', '.join(missing)} base URL not set")
    chat = _preflight_chat_enabled()
    chat_timeout = float(os.environ.get("GTA1_VLLM_PREFLIGHT_CHAT_TIMEOUT", "30"))
    details: dict[str, str] = {}
    listed: set[str] = set()

    def ready(role, url, api_key, pick_model) -> bool:
        ok, model, detail = query_vllm_models(url, timeout_sec=10, api_key=api_key)
        if ok:
            listed.add(role)
        else:
            listed.discard(role)
        if ok and chat and pick_model is not None:
            # One attempt per poll: this loop does the waiting and logging.
            ok, detail = check_vllm_chat_completion(
                url,
                api_key=api_key,
                model=pick_model(args, model),
                timeout_sec=chat_timeout,
                busy_wait_sec=0,
            )
        details[role] = detail
        return ok

    pending = servers
    down_limit = float(os.environ.get("GTA1_VLLM_WORKER_WAIT_SEC", "600"))
    busy_limit = float(os.environ.get("GTA1_VLLM_PREFLIGHT_CHAT_WAIT", "1800"))
    start = time.monotonic()
    last_log = -math.inf
    while True:
        pending = [server for server in pending if not ready(*server)]
        if not pending:
            return
        waited = time.monotonic() - start
        status = "; ".join(
            f"{role} at {url}: {details[role]}" for role, url, _key, _pick in pending
        )
        down = any(role not in listed for role, _url, _key, _pick in pending)
        if waited >= (down_limit if down else max(down_limit, busy_limit)):
            raise RuntimeError(f"vLLM not ready after {waited:.0f}s ({status})")
        if waited - last_log >= 60:
            logger.info("Waiting for vLLM (%.0fs): %s", waited, status)
            last_log = waited
        time.sleep(10)


def validate_vllm_urls_before_vm(
    args: argparse.Namespace, logger: logging.Logger
) -> None:
    """Validate planner/judge vLLM URLs before creating any VM."""
    if vllm_waits_in_workers():
        logger.info(
            "GTA1_VLLM_WAIT_IN_WORKERS=1: workers wait for vLLM after booting their VMs"
        )
        return
    errors = []

    # Strict reuse mode never calls the live planner; opt-in fallback does.
    if getattr(args, "reuse_actions_from", None) and not getattr(
        args, "reuse_actions_allow_live_fallback", False
    ):
        logger.info(
            "Skipping vLLM preflight checks (--reuse_actions_from strict replay mode)"
        )
    elif getattr(args, "use_vllm_planner", False):
        planner_url = getattr(args, "vllm_planner_base_url", None) or os.environ.get(
            "VLLM_PLANNER_BASE_URL", ""
        )
        planner_api_key = getattr(args, "vllm_planner_api_key", None) or os.environ.get(
            "VLLM_PLANNER_API_KEY"
        )
        if not planner_url or not planner_url.strip():
            errors.append(
                "vLLM planner required (use_vllm_planner) but vllm_planner_base_url / VLLM_PLANNER_BASE_URL not set."
            )
        else:
            ok, planner_model, detail = query_vllm_models(
                planner_url, api_key=planner_api_key
            )
            if not ok:
                errors.append(
                    f"vLLM planner at {planner_url} is not reachable ({detail}). "
                    "Start the planner vLLM server or fix the URL before creating VMs."
                )
            elif _preflight_chat_enabled():
                chat_ok, chat_detail = check_vllm_chat_completion(
                    planner_url,
                    api_key=planner_api_key,
                    model=_planner_preflight_model(args, planner_model),
                    timeout_sec=float(
                        os.environ.get("GTA1_VLLM_PREFLIGHT_CHAT_TIMEOUT", "30")
                    ),
                )
                if not chat_ok:
                    errors.append(
                        f"vLLM planner at {planner_url} failed generation preflight "
                        f"({chat_detail}). Start/restart the planner vLLM server or "
                        "reduce planner load before creating VMs."
                    )

    if getattr(args, "judge_seperate_vllm", False):
        judge_url = getattr(args, "vllm_judge_base_url", None) or os.environ.get(
            "VLLM_JUDGE_BASE_URL", ""
        )
        judge_api_key = getattr(args, "vllm_judge_api_key", None) or os.environ.get(
            "VLLM_JUDGE_API_KEY"
        )
        if not judge_url or not judge_url.strip():
            errors.append(
                "Judge vLLM required (judge_seperate_vllm) but vllm_judge_base_url / VLLM_JUDGE_BASE_URL not set."
            )
        else:
            ok, judge_model, detail = query_vllm_models(
                judge_url, api_key=judge_api_key
            )
            if not ok:
                errors.append(
                    f"vLLM judge at {judge_url} is not reachable ({detail}). "
                    "Start the judge vLLM server or fix the URL before creating VMs."
                )
            elif _preflight_chat_enabled():
                chat_ok, chat_detail = check_vllm_chat_completion(
                    judge_url,
                    api_key=judge_api_key,
                    model=_judge_preflight_model(args, judge_model),
                    timeout_sec=float(
                        os.environ.get("GTA1_VLLM_PREFLIGHT_CHAT_TIMEOUT", "30")
                    ),
                )
                if not chat_ok:
                    errors.append(
                        f"vLLM judge at {judge_url} failed generation preflight "
                        f"({chat_detail}). Start/restart the judge vLLM server or "
                        "reduce judge load before creating VMs."
                    )

    if errors:
        for error in errors:
            logger.error("%s", error)
        logger.error("Aborting before VM creation. Fix vLLM URLs and retry.")
        sys.exit(1)
