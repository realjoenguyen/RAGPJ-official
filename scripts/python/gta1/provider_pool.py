"""Dynamic provider pool for OSWorld workers.

Workers query the pool before each task to find a provider with capacity.
No internal counters — capacity is checked by querying real system state
(pgrep for QEMU count, docker ps for container count).

Acquire uses file-based locks (one per provider+host) so that only one
worker at a time can check capacity and proceed to create a VM, preventing
the TOCTOU stampede where many workers all see "available" simultaneously.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import logging
import math
import os
import socket
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from gta1.preflight import (
    VM_WEIGHT_ENV,
    docker_host_available_memory_slots,
    docker_host_running_container_count,
    singularity_host_max_launching,
    singularity_host_running_vm_count,
    singularity_host_running_vm_count_hostwide,
)

try:
    from desktop_env.providers.base import DEFAULT_RAM_SIZE
except ModuleNotFoundError:
    DEFAULT_RAM_SIZE = {"singularity": "5G"}

logger = logging.getLogger(__name__)


# Directory for per-slot lock files (survives across workers in the same run).
# Override with OSWORLD_PROVIDER_LOCK_DIR.
def _default_lock_dir() -> str:
    configured = (os.environ.get("OSWORLD_PROVIDER_LOCK_DIR") or "").strip()
    return configured or os.path.join(tempfile.gettempdir(), "osworld_provider_locks")


_LOCK_DIR = _default_lock_dir()
os.makedirs(_LOCK_DIR, exist_ok=True)

# Known provider names (anything else is treated as a singularity host shorthand)
_KNOWN_PROVIDERS = {"aws", "virtualbox", "vmware", "docker", "azure", "singularity"}

_MEMORY_UNITS_MB = {
    "k": 1.0 / 1024.0,
    "kb": 1.0 / 1024.0,
    "kib": 1.0 / 1024.0,
    "m": 1.0,
    "mb": 1.0,
    "mib": 1.0,
    "g": 1024.0,
    "gb": 1024.0,
    "gib": 1024.0,
    "t": 1024.0 * 1024.0,
    "tb": 1024.0 * 1024.0,
    "tib": 1024.0 * 1024.0,
}


def _normalize_host_label(host: Optional[str]) -> str:
    value = (host or "").strip().lower()
    if not value:
        return ""
    return value.split(".", 1)[0]


def provider_config_for_assignment(
    config: list[dict], provider_name: str, host: Optional[str]
) -> list[dict]:
    """Return one provider-pool entry pinned to a worker's assigned host.

    Parallel rollout expands ``pool_max`` for candidate QEMUs.  That expanded
    VM capacity must not let base workers spill into a higher-priority host.
    Duplicate specs for the same host are combined so their requested worker
    and effective-VM capacities remain additive.
    """
    normalized_provider = (provider_name or "").strip().lower()
    normalized_host = (host or "").strip().lower()
    matches = [
        entry
        for entry in config
        if (entry.get("provider") or "").strip().lower() == normalized_provider
        and (entry.get("host") or "").strip().lower() == normalized_host
    ]
    if not matches:
        return []

    combined = dict(matches[0])
    combined["max"] = sum(int(entry.get("max", 0)) for entry in matches)
    if any("pool_max" in entry for entry in matches):
        combined["pool_max"] = sum(
            int(entry.get("pool_max", entry.get("max", 0))) for entry in matches
        )
    if any(entry.get("disable_max_launching") for entry in matches):
        combined["disable_max_launching"] = True
    return [combined]


def _proxy_avoid_local_hosts() -> set[str]:
    raw_hosts = os.environ.get("OSWORLD_PROXY_AVOID_LOCAL_HOSTS", "")
    return {
        _normalize_host_label(host)
        for host in raw_hosts.split(",")
        if _normalize_host_label(host)
    }


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _parse_memory_mb(value: object, *, default_unit: str = "mb") -> Optional[float]:
    if value is None:
        return None
    raw = str(value).strip().lower().replace(" ", "")
    if not raw:
        return None
    number: list[str] = []
    unit: list[str] = []
    for char in raw:
        if char.isdigit() or char == ".":
            if unit:
                return None
            number.append(char)
        else:
            unit.append(char)
    if not number:
        return None
    multiplier = _MEMORY_UNITS_MB.get("".join(unit) or default_unit.lower())
    if multiplier is None:
        return None
    try:
        parsed = float("".join(number)) * multiplier
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _read_int_file(path: str) -> Optional[int]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except OSError:
        return None
    if not raw or raw == "max":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _local_cgroup_memory_limit_mb() -> Optional[float]:
    try:
        with open("/proc/self/cgroup", "r", encoding="utf-8") as f:
            cgroup_lines = [line.strip() for line in f if line.strip()]
    except OSError:
        return None

    candidates: list[str] = []
    for line in cgroup_lines:
        parts = line.split(":", 2)
        if len(parts) == 3 and parts[1] == "":
            rel = parts[2].lstrip("/")
            candidates.append(os.path.join("/sys/fs/cgroup", rel))
            break
    candidates.append("/sys/fs/cgroup")

    for start in candidates:
        current = start
        while current and current.startswith("/sys/fs/cgroup"):
            limit = _read_int_file(os.path.join(current, "memory.max"))
            if limit is not None:
                return limit / (1024.0 * 1024.0)
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
    return None


def _local_memtotal_mb() -> Optional[float]:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return float(line.split()[1]) / 1024.0
    except (OSError, IndexError, TypeError, ValueError):
        return None
    return None


def _remote_memory_probe_command() -> str:
    return (
        "cg=$(awk -F: '$1==\"0\" {print $3; exit}' /proc/self/cgroup 2>/dev/null); "
        'if [ -n "$cg" ]; then '
        'cur="/sys/fs/cgroup/${cg#/}"; '
        'while [ "$cur" != "/sys/fs/cgroup" ] && [ -n "$cur" ]; do '
        'if [ -r "$cur/memory.max" ]; then '
        'raw=$(cat "$cur/memory.max" 2>/dev/null); '
        'case "$raw" in ""|max|*[!0-9]*) ;; '
        '*) awk -v b="$raw" \'BEGIN {printf "%d", int(b/1048576)}\' && exit 0 ;; '
        "esac; "
        "fi; "
        'next=$(dirname "$cur"); [ "$next" = "$cur" ] && break; cur="$next"; '
        "done; "
        "fi; "
        "awk '/MemTotal:/ {printf \"%d\", int($2/1024)}' /proc/meminfo"
    )


def _singularity_host_total_memory_mb(host: Optional[str]) -> Optional[float]:
    explicit = _parse_memory_mb(
        os.environ.get("OSWORLD_PROVIDER_HOST_TOTAL_MB"), default_unit="mb"
    )
    if explicit is not None:
        return explicit

    normalized = (host or "").strip().lower()
    is_local = normalized in {"", "local", "localhost", "127.0.0.1"}
    if is_local:
        return _local_cgroup_memory_limit_mb() or _local_memtotal_mb()

    try:
        result = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                normalized,
                _remote_memory_probe_command(),
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except Exception as exc:
        logger.debug("host memory probe failed for %s: %s", host, exc)
        return None
    if result.returncode != 0:
        logger.debug(
            "host memory probe failed for %s: %s",
            host,
            (result.stderr or result.stdout or "").strip(),
        )
        return None
    try:
        value = float((result.stdout or "").strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _host_aliases(host: Optional[str]) -> set[str]:
    aliases = {_normalize_host_label(host)}
    local_labels = {"", "local", "localhost", "127.0.0.1"}
    if aliases & local_labels:
        aliases.update(local_labels)
        aliases.add(socket.gethostname().split(".", 1)[0].lower())
    for alias in list(aliases):
        if "_" in alias:
            base, suffix = alias.rsplit("_", 1)
            if suffix.isdigit() and base:
                aliases.add(base)
    aliases.discard("")
    return aliases


def _explicit_provider_host_cap(host: Optional[str]) -> Optional[int]:
    raw = (
        os.environ.get("OSWORLD_PROVIDER_HOST_VM_CAPS")
        or os.environ.get("OSWORLD_SINGULARITY_HOST_VM_CAPS")
        or ""
    )
    if not raw.strip():
        return None
    aliases = _host_aliases(host)
    wildcard: Optional[int] = None
    for token in raw.replace(",", " ").split():
        if ":" not in token:
            continue
        label, cap_raw = token.split(":", 1)
        try:
            cap = int(cap_raw)
        except (TypeError, ValueError):
            continue
        if cap <= 0:
            continue
        normalized = _normalize_host_label(label)
        if normalized == "*":
            wildcard = cap
        elif normalized in aliases:
            return cap
    return wildcard


def _provider_vm_memory_budget_mb() -> float:
    explicit = _parse_memory_mb(
        os.environ.get("OSWORLD_PROVIDER_PER_VM_MB"), default_unit="mb"
    )
    if explicit is not None:
        return explicit

    ram_mb = _parse_memory_mb(
        os.environ.get("RAM_SIZE", DEFAULT_RAM_SIZE["singularity"]),
        default_unit="g",
    )
    if ram_mb is None:
        ram_mb = _parse_memory_mb(DEFAULT_RAM_SIZE["singularity"], default_unit="g")
    overhead_mb = _parse_memory_mb(
        os.environ.get("OSWORLD_PROVIDER_VM_OVERHEAD_MB", "1536"),
        default_unit="mb",
    )
    return max(1.0, (ram_mb or 5120.0) + max(0.0, overhead_mb or 0.0))


def _singularity_memory_derived_host_cap(host: Optional[str]) -> Optional[int]:
    total_mb = _singularity_host_total_memory_mb(host)
    if total_mb is None:
        return None
    fraction = max(0.0, _env_float("OSWORLD_PROVIDER_HOST_CAP_FRACTION", 0.85))
    reserve_mb = max(
        0.0,
        _parse_memory_mb(
            os.environ.get("OSWORLD_PROVIDER_HOST_CAP_RESERVE_MB", "0"),
            default_unit="mb",
        )
        or 0.0,
    )
    per_vm_mb = _provider_vm_memory_budget_mb()
    usable_mb = (total_mb * fraction) - reserve_mb
    if usable_mb <= 0:
        return 1
    return max(1, int(math.floor(usable_mb / per_vm_mb)))


def _singularity_host_global_capacity(host: Optional[str]) -> Optional[int]:
    # An explicit cap only lowers the memory-derived one: on 2026-10-07 an
    # explicit 20 on vmhost1 (memory allows 16) ran the host out of memory.
    # ponytail: a failed remote memory probe (ssh down) keeps the explicit cap
    # for the pool's lifetime; local hosts read /proc/meminfo and never fail.
    # Retry the probe at admission if remote VM hosts come back into use.
    explicit = _explicit_provider_host_cap(host)
    derived = (
        _singularity_memory_derived_host_cap(host)
        if _env_flag("OSWORLD_PROVIDER_AUTO_HOST_CAP", True)
        else None
    )
    caps = [c for c in (explicit, derived) if c is not None]
    return min(caps) if caps else None


def _pressure_probe_command() -> str:
    # Plain `nproc` honors CPU affinity, including Slurm cpusets. Unset OpenMP
    # overrides first because run_gta.sh exports OMP_NUM_THREADS=1 for BLAS;
    # `nproc --all` would ignore both that override and the effective cpuset.
    return (
        "awk '/MemAvailable:/ {a=$2} /MemTotal:/ {t=$2} "
        'END {printf "%s %s", a, t}\' /proc/meminfo; '
        "printf ' '; awk '{print $1}' /proc/loadavg; "
        "printf ' '; env -u OMP_NUM_THREADS -u OMP_THREAD_LIMIT nproc"
    )


def _slot_pressure_sample(slot: "ProviderSlot") -> Optional[dict[str, float]]:
    """Return a small host-pressure sample for scheduling, or None if unavailable."""
    if slot.provider_name != "singularity":
        return None

    host = (slot.host or "").strip().lower()
    is_local = host in {"", "local", "localhost", "127.0.0.1"}
    cmd = _pressure_probe_command()
    try:
        if is_local:
            result = subprocess.run(
                ["bash", "-c", cmd],
                capture_output=True,
                text=True,
                timeout=5,
            )
        else:
            result = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=5",
                    host,
                    cmd,
                ],
                capture_output=True,
                text=True,
                timeout=8,
            )
    except Exception as exc:
        logger.debug(
            "provider pressure probe failed for %s/%s: %s",
            slot.provider_name,
            slot.host,
            exc,
        )
        return None

    if result.returncode != 0:
        logger.debug(
            "provider pressure probe failed for %s/%s: %s",
            slot.provider_name,
            slot.host,
            (result.stderr or result.stdout or "").strip(),
        )
        return None

    parts = (result.stdout or "").strip().split()
    if len(parts) < 4:
        return None
    try:
        mem_available_kb = float(parts[0])
        mem_total_kb = float(parts[1])
        load1 = float(parts[2])
        cores = max(1.0, float(parts[3]))
    except (TypeError, ValueError):
        return None
    return {
        "mem_available_mb": mem_available_kb / 1024.0,
        "mem_total_mb": mem_total_kb / 1024.0,
        "load1": load1,
        "cores": cores,
        "load_per_core": load1 / cores,
    }


def _slot_pressure_allows_launch(slot: "ProviderSlot") -> tuple[bool, str]:
    """Return whether this slot should receive a new normal-VM launch right now."""
    if not _env_flag("OSWORLD_PROVIDER_PRESSURE_SCHEDULING", True):
        return True, ""
    sample = _slot_pressure_sample(slot)
    if sample is None:
        return True, ""

    min_available_mb = _env_float("OSWORLD_PROVIDER_PRESSURE_MIN_FREE_MB", 4096.0)
    max_load_per_core = _env_float("OSWORLD_PROVIDER_PRESSURE_MAX_LOAD_PER_CORE", 4.0)
    reasons = []
    if min_available_mb > 0 and sample["mem_available_mb"] < min_available_mb:
        reasons.append(
            f"mem_available={sample['mem_available_mb']:.0f}MB < {min_available_mb:.0f}MB"
        )
    if max_load_per_core > 0 and sample["load_per_core"] > max_load_per_core:
        reasons.append(
            f"load_per_core={sample['load_per_core']:.2f} > {max_load_per_core:.2f}"
        )
    if reasons:
        return False, ", ".join(reasons)
    return True, ""


_WARNED_SLOT_ERRORS: set[str] = set()


def _warn_slot_error_once(slot: "ProviderSlot", exc: BaseException) -> None:
    """Log a slot-check failure at WARNING once per (slot, error type).

    These are never routine: a slot whose lock file or reservation file cannot
    be opened makes acquire_slot() return None forever, which used to be
    invisible because it was logged at DEBUG.
    """
    key = f"{slot.provider_name}/{slot.host}:{type(exc).__name__}"
    if key in _WARNED_SLOT_ERRORS:
        logger.debug("Error checking slot %s: %s", key, exc)
        return
    _WARNED_SLOT_ERRORS.add(key)
    logger.warning(
        "Provider slot %s/%s is unusable (%s: %s). Lock dir is %s; set "
        "OSWORLD_PROVIDER_LOCK_DIR if it is owned by another user.",
        slot.provider_name,
        slot.host,
        type(exc).__name__,
        exc,
        _LOCK_DIR,
    )


class SlotLock:
    """Handle returned by acquire_slot(); caller must release after VM creation."""

    def __init__(self, fd):
        self._fd = fd

    def release(self):
        """Release the file lock so the next worker can check capacity."""
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                self._fd.close()
            except Exception:
                pass
            self._fd = None

    def on_launch_accepted(self) -> None:
        """Release the outer slot lock once the provider accepted the launch."""
        self.release()

    def hold_capacity(self):
        """Context manager that keeps this VM counted while its owner restarts it."""
        return contextlib.nullcontext()

    def mark_ready(self) -> None:
        """No-op default for slots without launch reservations."""
        self.release()

    def mark_failed(self) -> None:
        """Default cleanup path for slots without launch reservations."""
        self.release()

    def __del__(self):
        self.release()


class SlotReservation(SlotLock):
    """Serialized-slot handle that keeps a launch reservation until cleared."""

    def __init__(self, slot: ProviderSlot, fd, reservation_id: str):
        super().__init__(fd)
        self._slot = slot
        self._reservation_id = reservation_id
        self._cleared = False

    def _with_slot_lock(self, fn) -> None:
        if self._fd is not None:
            fn()
            return
        temp_fd = open(self._slot._lock_path, "w")
        try:
            fcntl.flock(temp_fd, fcntl.LOCK_EX)
            fn()
        finally:
            try:
                fcntl.flock(temp_fd, fcntl.LOCK_UN)
            finally:
                temp_fd.close()

    def _clear_reservation(self) -> None:
        if self._cleared or not self._reservation_id:
            return

        def _clear() -> None:
            self._slot.prune_launch_reservations()
            reservations = self._slot._load_launch_reservations()
            updated = [
                entry
                for entry in reservations
                if entry.get("id") != self._reservation_id
            ]
            if len(updated) != len(reservations):
                self._slot._save_launch_reservations(updated)

        self._with_slot_lock(_clear)
        self._cleared = True

    def on_launch_accepted(self) -> None:
        """Release only the outer slot lock; keep the reservation active."""
        super().release()

    def hold_capacity(self):
        return self._slot.hold_capacity()

    def mark_ready(self) -> None:
        self._clear_reservation()
        super().release()

    def mark_failed(self) -> None:
        self._clear_reservation()
        super().release()

    def release(self):
        """Best-effort cleanup for callers using the old release-only contract."""
        self.mark_failed()


@dataclass
class ProviderSlot:
    """A provider+host combination with a capacity cap."""

    provider_name: str  # "singularity" or "docker"
    host: Optional[str]  # "local", "vmhost1", etc. None for docker.
    max_capacity: int  # slot cap for this run, clamped by global cap when present
    global_max_capacity: Optional[int] = None  # host-wide cap across all runs
    max_launching: Optional[int] = (
        None  # max VMs booting simultaneously; None = no limit
    )
    # Cap units one admission takes: 1 + candidates for a --parallel_rollout
    # base VM (VM_WEIGHT_ENV), so its candidates' room is held before they boot.
    vm_weight: int = 1
    _lock_path: str = field(init=False, repr=False)
    _reservation_path: str = field(init=False, repr=False)

    def __post_init__(self):
        # Deterministic lock file per provider+host so all workers contend on
        # the same file even though each process builds its own ProviderPool.
        safe_host = (self.host or "none").replace("/", "_").replace(":", "_")
        if self.provider_name == "singularity" and (
            (self.host or "").strip().lower() in ("", "local", "localhost", "127.0.0.1")
            or _normalize_host_label(self.host) == self._local_host_label()
        ):
            # Every spelling of this host must share one lock and reservation
            # file, or the host-wide cap misses the other spellings' launches.
            safe_host = "local"
        self._lock_path = os.path.join(
            _LOCK_DIR, f"{self.provider_name}_{safe_host}.lock"
        )
        self._reservation_path = os.path.join(
            _LOCK_DIR, f"{self.provider_name}_{safe_host}.launching.json"
        )

    @staticmethod
    def _reservation_ttl_seconds() -> float:
        raw = os.environ.get("OSWORLD_PROVIDER_RESERVATION_TTL_SECONDS", "1800")
        try:
            return max(60.0, float(raw))
        except (TypeError, ValueError):
            return 1800.0

    @staticmethod
    def _local_host_label() -> str:
        return socket.gethostname().split(".", 1)[0].lower()

    @staticmethod
    def _pid_is_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return True
        return True

    def _load_launch_reservations(self) -> list[dict]:
        if not os.path.isfile(self._reservation_path):
            return []
        try:
            with open(self._reservation_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return []
        return data if isinstance(data, list) else []

    def _save_launch_reservations(self, reservations: list[dict]) -> None:
        with open(self._reservation_path, "w", encoding="utf-8") as f:
            json.dump(reservations, f)

    def _reservation_is_stale(self, entry: dict, *, now: float) -> bool:
        if not isinstance(entry, dict):
            return True

        created_at = entry.get("created_at")
        try:
            created_at = float(created_at)
        except (TypeError, ValueError):
            return True

        # A restart hold lives as long as its VM, so only a dead owner ends it.
        if not entry.get("hold") and now - created_at > self._reservation_ttl_seconds():
            return True

        host = str(entry.get("host") or "").strip().lower()
        pid = entry.get("pid")
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return True

        if host == self._local_host_label() and not self._pid_is_alive(pid):
            return True

        return False

    def prune_launch_reservations(self) -> int:
        reservations = self._load_launch_reservations()
        if not reservations:
            return 0
        now = time.time()
        active = [
            entry
            for entry in reservations
            if not self._reservation_is_stale(entry, now=now)
        ]
        removed = len(reservations) - len(active)
        if removed:
            self._save_launch_reservations(active)
        return removed

    def launching_reservation_count(self) -> int:
        return len(self._load_launch_reservations())

    def launching_reservation_weight(self) -> int:
        """Cap units held by launch reservations (each entry's ``weight``)."""
        total = 0
        for entry in self._load_launch_reservations():
            try:
                total += max(0, int(entry.get("weight", 1)))
            except (TypeError, ValueError, AttributeError):
                total += 1
        return total

    @contextlib.contextmanager
    def hold_capacity(self):
        """Count one VM while its owner restarts it in place.

        A reset without loadvm stops QEMU, then starts it again. In that gap the
        VM is missing from the host count, so a waiting worker of any run passes
        the cap and the restarted VM puts the host over it. A launch reservation
        held across the restart keeps the count steady.
        """

        def _locked(fn):
            with open(self._lock_path, "w") as fd:
                fcntl.flock(fd, fcntl.LOCK_EX)
                return fn()

        reservation_id = _locked(lambda: self.create_launch_reservation(hold=True))
        try:
            yield
        finally:
            _locked(
                lambda: self._save_launch_reservations(
                    [
                        entry
                        for entry in self._load_launch_reservations()
                        if entry.get("id") != reservation_id
                    ]
                )
            )

    def create_launch_reservation(self, hold: bool = False) -> str:
        reservations = self._load_launch_reservations()
        reservation_id = uuid.uuid4().hex
        entry = {
            "id": reservation_id,
            "pid": os.getpid(),
            "host": self._local_host_label(),
            "created_at": time.time(),
            "weight": self.vm_weight,
        }
        if hold:
            entry["hold"] = True
        reservations.append(entry)
        self._save_launch_reservations(reservations)
        return reservation_id

    def _effective_count(self, running: Optional[int]) -> Optional[int]:
        launching = self.launching_reservation_weight()
        if running is None:
            # Reservations alone undercount the host, so an unknown count must
            # read as full rather than as the reservation count.
            return None
        return running + launching

    def check_available(self) -> bool:
        """Return True if this provider+host has room for one more VM."""
        if self.provider_name == "docker":
            available_slots, available, budget, detail = (
                docker_host_available_memory_slots()
            )
            if available_slots is None:
                logger.debug(
                    "docker: RAM slot count unavailable, treating as full: %s",
                    detail,
                )
                return False

            launching = self.launching_reservation_count()
            if launching >= available_slots:
                logger.debug(
                    "docker: no RAM launch slots available "
                    "(available_slots=%d, launching=%d, available=%s, budget=%s)",
                    available_slots,
                    launching,
                    available,
                    budget,
                )
                return False
            return True

        if self.provider_name == "singularity":
            running = singularity_host_running_vm_count(self.host)
            effective = self._effective_count(running)
            if effective is None:
                # Cannot determine VM count — refuse to launch.
                logger.debug(
                    "singularity host=%s: VM count unavailable, treating as full",
                    self.host,
                )
                return False
            # The configured provider capacity is a hard cap. Pressure scheduling
            # can only reject additional launches; it must not expand local slots
            # past the user-requested provider split.
            if effective + self.vm_weight > self.max_capacity:
                return False
            if self.global_max_capacity is not None:
                global_running = singularity_host_running_vm_count_hostwide(self.host)
                global_effective = self._effective_count(global_running)
                if global_effective is None:
                    logger.debug(
                        "singularity host=%s: host-wide VM count unavailable, "
                        "treating global cap as full",
                        self.host,
                    )
                    return False
                if global_effective + self.vm_weight > self.global_max_capacity:
                    logger.debug(
                        "singularity host=%s: global host cap full "
                        "(host_wide=%d, weight=%d, cap=%d)",
                        self.host,
                        global_effective,
                        self.vm_weight,
                        self.global_max_capacity,
                    )
                    return False
            # Gate concurrent launches (boot storms) independently of total capacity.
            if self.max_launching is not None:
                launching = self.launching_reservation_count()
                if launching >= self.max_launching:
                    return False
            return True

        # Unknown provider — assume available
        return True

    def launch_gate_saturated(self) -> bool:
        """Check the boot gate under the reservation lock."""
        if self.max_launching is None:
            return False
        lock_fd = open(self._lock_path, "w")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            self.prune_launch_reservations()
            return self.launching_reservation_count() >= self.max_launching
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                lock_fd.close()

    def current_count(self) -> Optional[int]:
        """Return current running VM count for this slot."""
        if self.provider_name == "docker":
            return self._effective_count(docker_host_running_container_count())
        if self.provider_name == "singularity":
            return self._effective_count(singularity_host_running_vm_count(self.host))
        return None

    def global_current_count(self) -> Optional[int]:
        """Return the host-wide running VM count for singularity slots."""
        if self.provider_name != "singularity":
            return None
        return self._effective_count(
            singularity_host_running_vm_count_hostwide(self.host)
        )


class ProviderPool:
    """Pool of provider slots that workers query to find capacity."""

    def __init__(self, slots: list[ProviderSlot]):
        self.slots = slots

    @staticmethod
    def _needs_serialized_lock(slot: ProviderSlot) -> bool:
        """Return True if this slot needs a blocking lock to prevent stampedes.

        Docker and remote singularity use probes with a larger TOCTOU window,
        so they hold the slot lock until the provider accepts the launch.
        Local singularity uses a short reservation-only critical section below:
        pgrep is fast, but a just-approved launch is not visible as QEMU yet.
        """
        if slot.provider_name == "docker":
            return True
        if slot.provider_name == "singularity":
            host = (slot.host or "").strip().lower()
            if host in ("local", "localhost", "127.0.0.1", ""):
                return False
            return True  # remote SSH check has TOCTOU risk
        return False

    @staticmethod
    def _is_local_singularity_slot(slot: ProviderSlot) -> bool:
        host = (slot.host or "").strip().lower()
        return slot.provider_name == "singularity" and host in (
            "local",
            "localhost",
            "127.0.0.1",
            "",
        )

    @classmethod
    def _slot_is_eligible(
        cls,
        slot: ProviderSlot,
        *,
        task_requires_proxy: bool = False,
        current_server: Optional[str] = None,
    ) -> bool:
        if not task_requires_proxy:
            return True

        # Some execution hosts can launch local VMs fine, but their local VMs
        # do not reliably reach the upstream paid proxy. Keep proxy tasks off
        # those "local" slots while still letting non-proxy tasks use them.
        if cls._is_local_singularity_slot(slot):
            execution_host = _normalize_host_label(current_server)
            if execution_host and execution_host in _proxy_avoid_local_hosts():
                return False

        return True

    def eligible_slots(
        self,
        *,
        task_requires_proxy: bool = False,
        current_server: Optional[str] = None,
    ) -> list[ProviderSlot]:
        """Return slots that are allowed for this task before capacity checks."""
        return [
            slot
            for slot in self.slots
            if self._slot_is_eligible(
                slot,
                task_requires_proxy=task_requires_proxy,
                current_server=current_server,
            )
        ]

    def launch_gate_saturated(
        self,
        *,
        task_requires_proxy: bool = False,
        current_server: Optional[str] = None,
    ) -> bool:
        """Return whether an eligible slot is temporarily boot-gate limited."""
        for slot in self.eligible_slots(
            task_requires_proxy=task_requires_proxy,
            current_server=current_server,
        ):
            try:
                if slot.launch_gate_saturated():
                    return True
            except Exception:
                continue
        return False

    def describe_unavailability(
        self,
        *,
        task_requires_proxy: bool = False,
        current_server: Optional[str] = None,
    ) -> str:
        """Return a one-line reason why no slot is currently acquirable.

        Used by workers to explain a long provider wait instead of retrying
        silently.
        """
        slots = self.eligible_slots(
            task_requires_proxy=task_requires_proxy,
            current_server=current_server,
        )
        if not slots:
            return "no eligible provider slots for this task"
        parts = []
        for slot in slots:
            label = f"{slot.provider_name}/{slot.host or 'none'}"
            try:
                pressure_ok, pressure_reason = _slot_pressure_allows_launch(slot)
                if not pressure_ok:
                    parts.append(f"{label}: host pressure ({pressure_reason})")
                    continue
                running = None
                if slot.provider_name == "singularity":
                    running = singularity_host_running_vm_count(slot.host)
                launching = slot.launching_reservation_count()
                if running is None and slot.provider_name == "singularity":
                    parts.append(f"{label}: VM count probe failed (treated as full)")
                else:
                    parts.append(
                        f"{label}: running={running} launching={launching} "
                        f"cap={slot.max_capacity}"
                    )
            except Exception as exc:
                parts.append(f"{label}: check raised {type(exc).__name__}: {exc}")
        return "; ".join(parts)

    def _acquire_serialized_slot(
        self, slot: ProviderSlot, *, blocking: bool
    ) -> tuple[Optional[tuple[ProviderSlot, SlotLock]], bool]:
        """Try to acquire a serialized slot.

        Returns ``(result, busy)`` where ``busy`` means another worker is
        currently holding this slot's launch lock.
        """
        lock_fd = open(slot._lock_path, "w")
        lock_flags = fcntl.LOCK_EX
        if not blocking:
            lock_flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(lock_fd, lock_flags)
        except OSError as exc:
            lock_fd.close()
            if (not blocking) and exc.errno in (errno.EACCES, errno.EAGAIN):
                logger.debug(
                    "Slot %s/%s lock busy; checking lower-priority providers",
                    slot.provider_name,
                    slot.host,
                )
                return None, True
            logger.debug(
                "Slot %s/%s lock error, skipping: %s",
                slot.provider_name,
                slot.host,
                exc,
            )
            return None, False

        slot.prune_launch_reservations()
        if slot.check_available():
            reservation_id = slot.create_launch_reservation()
            return (slot, SlotReservation(slot, lock_fd, reservation_id)), False

        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()
        return None, False

    def _acquire_reserved_slot(
        self, slot: ProviderSlot
    ) -> Optional[tuple[ProviderSlot, SlotLock]]:
        """Atomically check capacity and reserve a launch without holding the lock."""
        lock_fd = open(slot._lock_path, "w")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            slot.prune_launch_reservations()
            if not slot.check_available():
                return None
            reservation_id = slot.create_launch_reservation()
            return slot, SlotReservation(slot, None, reservation_id)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                lock_fd.close()

    def acquire_slot(
        self,
        *,
        task_requires_proxy: bool = False,
        current_server: Optional[str] = None,
    ) -> Optional[tuple[ProviderSlot, SlotLock]]:
        """Return (slot, lock) for the first slot with capacity, or None.

        For Docker and remote singularity, workers first do a non-blocking pass
        over serialized slots. If a higher-priority slot is already launching a
        VM elsewhere, we skip it temporarily so lower-priority providers can
        start in parallel instead of waiting on that lock. If nothing else is
        immediately available, we then block on the busy serialized slots in
        priority order.

        For local singularity (pgrep-based count), no lock is held — workers
        check concurrently since the count is accurate and near-instant.

        The caller MUST call lock.release() after the VM is created (or on
        failure) so that the next worker can proceed.
        """
        busy_slots: list[ProviderSlot] = []
        for slot in self.eligible_slots(
            task_requires_proxy=task_requires_proxy,
            current_server=current_server,
        ):
            try:
                pressure_ok, pressure_reason = _slot_pressure_allows_launch(slot)
                if not pressure_ok:
                    logger.debug(
                        "Skipping provider slot %s/%s due to host pressure: %s",
                        slot.provider_name,
                        slot.host,
                        pressure_reason,
                    )
                    continue

                if not self._needs_serialized_lock(slot):
                    if self._is_local_singularity_slot(slot):
                        result = self._acquire_reserved_slot(slot)
                        if result is not None:
                            return result
                    continue

                result, busy = self._acquire_serialized_slot(slot, blocking=False)
                if result is not None:
                    return result
                if busy:
                    busy_slots.append(slot)
            except Exception as e:
                _warn_slot_error_once(slot, e)
                continue

        for slot in busy_slots:
            try:
                pressure_ok, pressure_reason = _slot_pressure_allows_launch(slot)
                if not pressure_ok:
                    logger.debug(
                        "Skipping busy provider slot %s/%s due to host pressure: %s",
                        slot.provider_name,
                        slot.host,
                        pressure_reason,
                    )
                    continue
                result, _ = self._acquire_serialized_slot(slot, blocking=True)
                if result is not None:
                    return result
            except Exception as e:
                logger.debug(
                    "Error waiting on slot %s/%s: %s",
                    slot.provider_name,
                    slot.host,
                    e,
                )
        return None

    @classmethod
    def from_config(cls, config: list[dict]) -> ProviderPool:
        """Create a ProviderPool from _provider_pool_config.

        Config format: [{"provider": "singularity", "host": "local", "max": 5}, ...]
        Slots are sorted by priority: local singularity > remote singularity > docker.
        """
        slots = []
        for entry in config:
            prov = entry["provider"]
            host = entry.get("host")
            requested_capacity = int(entry.get("pool_max", entry.get("max", 1)))
            max_capacity = requested_capacity
            global_max_capacity = None
            # Auto-compute max_launching for singularity slots (local + vmhost1)
            # to gate boot storms while allowing higher total capacity (2x).
            max_launch = None
            vm_weight = 1
            if prov == "singularity":
                try:
                    vm_weight = max(1, int(os.environ.get(VM_WEIGHT_ENV) or 1))
                except ValueError:
                    vm_weight = 1
                global_max_capacity = _singularity_host_global_capacity(host)
                if global_max_capacity is not None:
                    max_capacity = min(requested_capacity, global_max_capacity)
                    logger.info(
                        "Slot %s/%s: global_host_cap=%d, requested_capacity=%d, "
                        "effective_capacity=%d",
                        prov,
                        host,
                        global_max_capacity,
                        requested_capacity,
                        max_capacity,
                    )
                h = (host or "").strip().lower()
                if entry.get("disable_max_launching"):
                    logger.info(
                        "Slot %s/%s: max_launching disabled by provider config",
                        prov,
                        host,
                    )
                elif h in ("local", "localhost", "127.0.0.1", ""):
                    max_launch = singularity_host_max_launching(host)
                    logger.info(
                        "Slot %s/%s: max_launching=%d (boot storm gate)",
                        prov,
                        host,
                        max_launch,
                    )
            slots.append(
                ProviderSlot(
                    provider_name=prov,
                    host=host,
                    max_capacity=max_capacity,
                    global_max_capacity=global_max_capacity,
                    max_launching=max_launch,
                    vm_weight=vm_weight,
                )
            )

        # Priority: local singularity first, then remote singularity, then docker
        def _slot_priority(s: ProviderSlot) -> int:
            if s.provider_name == "singularity" and s.host in (
                "local",
                "localhost",
                "127.0.0.1",
                None,
            ):
                return 0  # local singularity
            if s.provider_name == "singularity":
                return 1  # remote singularity (vmhost1, etc.)
            if s.provider_name == "docker":
                return 2
            return 3  # everything else (aws, etc.)

        slots.sort(key=_slot_priority)
        return cls(slots)

    def total_capacity(self) -> int:
        """Sum of all slots' max capacities."""
        return sum(s.max_capacity for s in self.slots)

    def status_summary(
        self,
        *,
        task_requires_proxy: bool = False,
        current_server: Optional[str] = None,
    ) -> str:
        """Human-readable summary of current capacity for eligible slots."""
        eligible_slots = self.eligible_slots(
            task_requires_proxy=task_requires_proxy,
            current_server=current_server,
        )
        if not eligible_slots:
            return "no eligible providers"
        parts = []
        for s in eligible_slots:
            label = s.host or s.provider_name
            count = s.current_count()
            count_str = str(count) if count is not None else "?"
            part = f"{label}:{count_str}/{s.max_capacity}"
            if s.global_max_capacity is not None:
                global_count = s.global_current_count()
                global_count_str = (
                    str(global_count) if global_count is not None else "?"
                )
                part += f" host:{global_count_str}/{s.global_max_capacity}"
            parts.append(part)
        return ", ".join(parts)


def resolve_provider_from_name(name: str) -> tuple[str, Optional[str]]:
    """Resolve a --providers token to (provider_name, host).

    Known providers (docker, aws, etc.) map directly.
    Unknown names (local, vmhost1, gpu-node11) map to singularity + host.
    """
    name_lower = name.strip().lower()
    if name_lower in _KNOWN_PROVIDERS:
        return name_lower, None
    # Treat as singularity host shorthand
    return "singularity", name_lower
