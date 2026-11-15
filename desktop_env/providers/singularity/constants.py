"""
Constants, environment-variable helpers, and small utility functions shared
across the Singularity provider package.
"""

import os
import re
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Environment-variable helpers
# ---------------------------------------------------------------------------


def _env_int(name: str, default: int, min_value: int) -> int:
    """Read integer env var with clamp and safe fallback."""
    try:
        return max(min_value, int(os.getenv(name, str(default))))
    except Exception:
        return default


def _env_float(name: str, default: float, min_value: float) -> float:
    """Read float env var with clamp and safe fallback."""
    try:
        return max(min_value, float(os.getenv(name, str(default))))
    except Exception:
        return default


# ---------------------------------------------------------------------------
# Small utility functions
# ---------------------------------------------------------------------------


def _workspace_dir() -> Path:
    workspace_dir = os.environ.get(
        "OSWORLD_WORKSPACE",
        os.path.dirname(os.path.abspath(__file__ + "/../../../")),
    )
    return Path(workspace_dir)


def _workspace_state_dir() -> Path:
    return _workspace_dir() / ".singularity-state"


def _sanitize_host_key(host: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(host).strip().lower())


def _normalize_remote_vm_host(raw_host: Optional[str]) -> Optional[str]:
    host = (raw_host or "").strip()
    if host.lower() in {"", "local", "localhost", "none"}:
        return None
    # If the target host is the machine we're already running on, skip SSH.
    import socket

    local_hostname = socket.gethostname()
    if host == local_hostname or host.lower() == local_hostname.lower():
        return None
    # Also handle short-name vs FQDN mismatch (e.g. "gpu-node10" vs "gpu-node10.example.com")
    if host.split(".")[0].lower() == local_hostname.split(".")[0].lower():
        return None
    return host


def _append_bind_if_file(cmd: list[str], src: Path, dst: str) -> None:
    if src.is_file():
        cmd.extend(["--bind", f"{src}:{dst}:ro"])


def _export_to_singularity_env(env: dict[str, str], key: str, value: str) -> None:
    env[key] = value
    env[f"SINGULARITYENV_{key}"] = value
    env[f"APPTAINERENV_{key}"] = value


def _local_overlay_base() -> Optional[str]:
    """Return the base directory for local (non-NFS) overlay/storage dirs.

    Returns None if the user explicitly set the env var to empty string,
    meaning "use the old NFS-based overlay location".
    """
    val = os.environ.get(LOCAL_OVERLAY_BASE_ENV)
    if val is not None:
        return val if val else None  # explicit "" → None (use NFS)
    return LOCAL_OVERLAY_BASE_DEFAULT


# ---------------------------------------------------------------------------
# Timing / retry constants
# ---------------------------------------------------------------------------

WAIT_TIME = 3
RETRY_INTERVAL = 0.5  # Poll readiness often; VM boot dominates total time
# Short timeouts for readiness check so each failed attempt fails fast (~2–4s instead of ~10s)
READINESS_CONNECT_TIMEOUT = 2
READINESS_READ_TIMEOUT = 4
# Per-attempt timeout for the port-allocation lock. Lock is held only for port
# allocation + local setup (SSH mkdir runs outside the lock). Retries reduce
# contention without one very long wait.
LOCK_TIMEOUT = _env_int("SINGULARITY_PORT_LOCK_TIMEOUT", default=60, min_value=1)
LOCK_ACQUIRE_RETRIES = _env_int(
    "SINGULARITY_LOCK_ACQUIRE_RETRIES", default=5, min_value=1
)
LOCK_RETRY_DELAY_SEC = _env_float(
    "SINGULARITY_LOCK_RETRY_DELAY_SEC", default=3.0, min_value=0.5
)

# Remote SSH mkdir robustness (for remote VM hosts like gpu-node11).
REMOTE_MKDIR_RETRIES = _env_int(
    "SINGULARITY_REMOTE_MKDIR_RETRIES", default=5, min_value=1
)
REMOTE_MKDIR_TIMEOUT_SEC = _env_int(
    "SINGULARITY_REMOTE_MKDIR_TIMEOUT_SEC", default=90, min_value=5
)
REMOTE_MKDIR_RETRY_DELAY_SEC = _env_float(
    "SINGULARITY_REMOTE_MKDIR_RETRY_DELAY_SEC", default=3.0, min_value=0.1
)

# Remote SSH readiness for singularity_server hosts. These hosts should already
# be online; fail fast so worker preflight can skip a bad host instead of
# hanging on the first remote setup command. Set timeout=0 to wait indefinitely.
REMOTE_SSH_CONNECT_TIMEOUT_SEC = _env_int(
    "SINGULARITY_REMOTE_SSH_CONNECT_TIMEOUT_SEC", default=5, min_value=1
)
REMOTE_SSH_WAIT_TIMEOUT_SEC = _env_int(
    "SINGULARITY_REMOTE_SSH_WAIT_TIMEOUT_SEC", default=15, min_value=0
)
REMOTE_SSH_RETRY_DELAY_SEC = _env_float(
    "SINGULARITY_REMOTE_SSH_RETRY_DELAY_SEC", default=3.0, min_value=0.1
)
REMOTE_SSH_LOG_EVERY = _env_int(
    "SINGULARITY_REMOTE_SSH_LOG_EVERY", default=5, min_value=1
)
REMOTE_LAUNCH_GRACE_SEC = _env_float(
    "SINGULARITY_REMOTE_LAUNCH_GRACE_SEC", default=0.6, min_value=0.1
)

# Remote KVM detection robustness for SSH VM hosts. A single failed SSH probe
# can incorrectly disable acceleration for the whole VM; use retries + cache.
REMOTE_KVM_CHECK_RETRIES = _env_int(
    "SINGULARITY_REMOTE_KVM_CHECK_RETRIES", default=3, min_value=1
)
REMOTE_KVM_CHECK_TIMEOUT_SEC = _env_int(
    "SINGULARITY_REMOTE_KVM_CHECK_TIMEOUT_SEC", default=10, min_value=3
)
REMOTE_KVM_CHECK_RETRY_DELAY_SEC = _env_float(
    "SINGULARITY_REMOTE_KVM_CHECK_RETRY_DELAY_SEC", default=1.0, min_value=0.1
)
REMOTE_KVM_CACHE_TTL_SEC = _env_int(
    "SINGULARITY_REMOTE_KVM_CACHE_TTL_SEC", default=300, min_value=0
)
REMOTE_KVM_CACHE_LOCK_TIMEOUT_SEC = _env_int(
    "SINGULARITY_REMOTE_KVM_CACHE_LOCK_TIMEOUT_SEC", default=20, min_value=1
)

# Same image as Docker provider; Singularity pulls from Docker Hub
DOCKER_IMAGE = "docker://happysixd/osworld-docker"

# Timeout for the one-time `singularity pull` that converts docker:// to a local SIF.
SIF_PULL_TIMEOUT_SEC = _env_int(
    "SINGULARITY_SIF_PULL_TIMEOUT_SEC", default=600, min_value=60
)
# Where to store the pre-pulled SIF (next to the VM image by default).
# Set SINGULARITY_SIF_CACHE_DIR to override (e.g. /tmp/osworld-sif-cache).
SIF_CACHE_DIR_ENV = "SINGULARITY_SIF_CACHE_DIR"

# Use local disk for overlays/storage instead of NFS.  NFS overlays can go
# read-only on transient NFS errors (Errno 30).  Set to empty string "" to
# fall back to the old behaviour (next to VM image on NFS).
LOCAL_OVERLAY_BASE_ENV = "SINGULARITY_LOCAL_OVERLAY_BASE"
LOCAL_OVERLAY_BASE_DEFAULT = "/tmp/osworld-singularity"

# Root of the per-instance QMP vmstate dirs. Set it to a reflink-capable
# filesystem (scripts/bash/mount_vmstate_xfs.sh: XFS on a loop image in
# /dev/shm) so the K per-candidate vmstate copies share the master's blocks
# instead of costing K full copies of guest RAM on tmpfs.
QMP_VMSTATE_ROOT_ENV = "OSWORLD_QMP_VMSTATE_ROOT"
QMP_VMSTATE_ROOT_DEFAULT = "/dev/shm/osworld-qmp-vmstate"


def qmp_vmstate_root() -> str:
    return os.environ.get(QMP_VMSTATE_ROOT_ENV, "").strip() or QMP_VMSTATE_ROOT_DEFAULT


def qmp_vmstate_reflink_root() -> Optional[str]:
    """Return the configured vmstate root when it is a reflink filesystem.

    Only an explicit OSWORLD_QMP_VMSTATE_ROOT counts: the default tmpfs root
    makes full copies, so copy admission and preflight still budget for them.
    """
    return os.environ.get(QMP_VMSTATE_ROOT_ENV, "").strip() or None


def under_qmp_vmstate_reflink_root(path: Optional[str]) -> bool:
    root = qmp_vmstate_reflink_root()
    return bool(root and path and (path == root or path.startswith(root.rstrip("/") + "/")))

# Base ports for dynamic allocation (per-host uniqueness is enforced via a lock)
DEFAULT_SERVER_PORT = 5000
DEFAULT_VNC_PORT = 8006
DEFAULT_CHROMIUM_PORT = 9222
DEFAULT_VLC_PORT = 8080
DEFAULT_MONITOR_PORT = 7100
DEFAULT_QMP_PORT = 7200
DEFAULT_QGA_PORT = 7300
DEFAULT_WEBSOCKET_PORT = 5700
DEFAULT_SSH_PORT = 2222
DEFAULT_RDP_PORT = 3390
# Host-side base for the forwarded guest app REST port (guest 8000). Used by
# ScienceBoard apps (Celestia/KAlgebra/GrassGIS bind «PORTLIKE»/FLASK_PORT=8000
# inside the guest). Base 18000 avoids host-side services like vLLM on 8000.
DEFAULT_APP_PORT = 18000
