"""
Singularity VM launch preparation, command construction, and remote startup.
"""

import base64
import hashlib
import json
import logging
import os
import shlex
import socket
import subprocess
import time
from pathlib import Path
from typing import Optional

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from desktop_env.qga_policy import qga_allowed_for_current_mode
from desktop_env.providers.singularity.constants import (
    REMOTE_LAUNCH_GRACE_SEC,
    REMOTE_MKDIR_RETRIES,
    REMOTE_MKDIR_RETRY_DELAY_SEC,
    REMOTE_MKDIR_TIMEOUT_SEC,
    REMOTE_SSH_CONNECT_TIMEOUT_SEC,
    REMOTE_SSH_RETRY_DELAY_SEC,
    SIF_CACHE_DIR_ENV,
    qmp_vmstate_root,
    _append_bind_if_file,
    _export_to_singularity_env,
    _local_overlay_base,
    qmp_vmstate_root,
)
from desktop_env.providers.singularity.orphan_cleanup import (
    MANAGED_VM_ENV,
    _ORPHAN_GRACE_SEC,
    _orphan_swept_bases,
    _qmp_vmstate_sweep_root,
    _sweep_orphaned_instance_dirs,
)
from desktop_env.providers.singularity.remote import _wait_for_remote_ssh_ready
from desktop_env.providers.singularity.sif_cache import _ensure_sif_cached
from desktop_env.qemu_crash_logging import (
    qemu_stderr_path,
    qemu_status_path,
)


logger = logging.getLogger("desktopenv.providers.singularity.SingularityProvider")
_MONITOR_HOST_PROBE_SCRIPT = (
    Path(__file__).resolve().parents[3] / "monitor" / "monitor_host_probe.py"
)


class SingularityLaunchPressureError(RuntimeError):
    """Raised when host pressure stays too high for a safe VM cold boot."""


class SingularityRemoteHostUnavailableError(RuntimeError):
    """Raised when a remote Singularity host fails a required SSH setup step."""


class SingularityReflinkCloneError(RuntimeError):
    """Raised when opt-in per-VM reflink clone provisioning fails."""


_TRUE_VALUES = {"1", "true", "yes", "on", "y"}


def _remote_orphan_guard_script(remote_path: str) -> str:
    """Build a remote, fail-closed reference scan plus directory removal."""
    encoded_path = base64.b64encode(remote_path.encode()).decode()
    return (
        "set -u; "
        f"path=$(printf %s {shlex.quote(encoded_path)} | base64 -d); "
        'uid=$(id -u); self="$$"; '
        "for proc in /proc/[0-9]*; do "
        'p=${proc##*/}; [ "$p" = "$self" ] && continue; '
        'owner=$(stat -c %u "$proc" 2>/dev/null) || continue; '
        '[ "$owner" = "$uid" ] || continue; '
        'cmd=$(tr "\\0" " " < "$proc/cmdline" 2>/dev/null) || exit 21; '
        'case "$cmd" in *"$path"*) exit 20;; esac; '
        'comm=$(cat "$proc/comm" 2>/dev/null) || exit 21; '
        'case "$comm" in qemu|qemu-system*|apptainer*|singularity*) '
        'ls "$proc/fd" >/dev/null 2>&1 || exit 21; '
        'for fd in "$proc"/fd/*; do '
        'target=$(readlink "$fd" 2>/dev/null) || continue; '
        'case "$target" in "$path"|"$path"/*|"$path (deleted)"|'
        '"$path"/*" (deleted)") exit 20;; esac; '
        "done;; esac; done; "
        'rm -rf -- "$path"; [ ! -e "$path" ]'
    )


_REFLINK_CLONE_ENV = "SINGULARITY_VM_REFLINK_CLONE"
_REFLINK_CLONE_TIMEOUT_ENV = "SINGULARITY_VM_REFLINK_CLONE_TIMEOUT_SEC"
_QEMU_VM_COUNT_CMD = 'pgrep -u "$(id -un)" -f "^qemu-system" 2>/dev/null | wc -l'
_ORPHAN_SWEEP_INTERVAL_ENV = "SINGULARITY_ORPHAN_SWEEP_INTERVAL_SEC"
_ORPHAN_SWEEP_INTERVAL_DEFAULT_SEC = 300.0


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUE_VALUES


def _env_timeout_seconds(name: str, default: int) -> int:
    try:
        return max(1, int(float(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default


def _orphan_sweep_interval_seconds() -> float:
    try:
        return max(
            0.0,
            float(
                os.environ.get(
                    _ORPHAN_SWEEP_INTERVAL_ENV,
                    str(_ORPHAN_SWEEP_INTERVAL_DEFAULT_SEC),
                )
            ),
        )
    except (TypeError, ValueError):
        return _ORPHAN_SWEEP_INTERVAL_DEFAULT_SEC


def _try_acquire_orphan_sweep_lease(
    lock_root: Path,
    sweep_key: str,
) -> Optional[tuple[FileLock, Path]]:
    """Return one nonblocking cross-process sweep lease, or ``None``.

    Orphan cleanup is best effort. Under multi-worker startup, making every
    process scan the same local/remote process tables adds tens of seconds and
    creates avoidable SSH load. One worker performs the conservative sweep;
    contenders proceed directly to launch. A short freshness stamp also avoids
    repeating the scan for every new VM in the same run.
    """
    lock_root.mkdir(parents=True, exist_ok=True)
    key_hash = hashlib.sha256(sweep_key.encode("utf-8")).hexdigest()[:20]
    lock_path = lock_root / f".orphan-sweep-{key_hash}.lock"
    stamp_path = lock_root / f".orphan-sweep-{key_hash}.stamp"
    lock = FileLock(str(lock_path))
    try:
        lock.acquire(timeout=0)
    except FileLockTimeout:
        return None

    interval_s = _orphan_sweep_interval_seconds()
    try:
        stamp_age_s = time.time() - stamp_path.stat().st_mtime
    except OSError:
        stamp_age_s = None
    if interval_s > 0 and stamp_age_s is not None and stamp_age_s < interval_s:
        lock.release()
        return None
    return lock, stamp_path


def _finish_orphan_sweep_lease(lease: tuple[FileLock, Path]) -> None:
    lock, stamp_path = lease
    try:
        stamp_path.touch()
    except OSError as exc:
        logger.debug("Could not update orphan sweep stamp %s: %s", stamp_path, exc)
    finally:
        lock.release()


def _vm_image_bind_specs(path_to_vm: str) -> list[str]:
    vm_path = Path(path_to_vm)
    vm_dir = vm_path.parent
    vm_source = vm_path.resolve()
    vm_dir_source = vm_dir.resolve()
    if vm_dir_source != vm_dir:
        backing_dir_bind_source = vm_dir_source.parent
        backing_dir_bind_dest = backing_dir_bind_source
    else:
        backing_dir_bind_source = vm_dir_source
        backing_dir_bind_dest = vm_dir
    return [
        f"{backing_dir_bind_source}:{backing_dir_bind_dest}:ro",
        f"{vm_source}:/System.qcow2:ro",
    ]


def _vm_image_backing_bind_specs(path_to_vm: str) -> list[str]:
    """Return only the directory bind needed for qcow2 backing chains."""
    return _vm_image_bind_specs(path_to_vm)[:1]


def _local_filesystem_type(path: str | Path) -> str:
    try:
        result = subprocess.run(
            ["stat", "-f", "-c", "%T", str(path)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as exc:
        return f"unknown:{exc}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        return f"unknown:{detail}" if detail else "unknown"
    return (result.stdout or "").strip() or "unknown"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _parse_memory_size_mb(value: object) -> Optional[float]:
    """Parse RAM_SIZE-style values such as 512M, 3.5GB, or 4096 into MiB."""
    if value is None:
        return None
    raw = str(value).strip().upper().replace(" ", "")
    if not raw:
        return None

    unit_to_mb = {
        "TIB": 1024.0 * 1024.0,
        "TB": 1024.0 * 1024.0,
        "T": 1024.0 * 1024.0,
        "GIB": 1024.0,
        "GB": 1024.0,
        "G": 1024.0,
        "MIB": 1.0,
        "MB": 1.0,
        "M": 1.0,
        "KIB": 1.0 / 1024.0,
        "KB": 1.0 / 1024.0,
        "K": 1.0 / 1024.0,
    }
    multiplier = 1.0
    number = raw
    for suffix, suffix_multiplier in unit_to_mb.items():
        if raw.endswith(suffix):
            multiplier = suffix_multiplier
            number = raw[: -len(suffix)]
            break
    try:
        mb = float(number) * multiplier
    except (TypeError, ValueError):
        return None
    if mb < 0:
        return None
    return mb


def _projected_vm_memory_mb(environment: dict[str, str]) -> float:
    """Return the memory to reserve for the VM about to be launched."""
    override = os.environ.get("SINGULARITY_LAUNCH_PROJECTED_VM_MB")
    if override is not None:
        parsed_override = _parse_memory_size_mb(override)
        if parsed_override is not None:
            return parsed_override

    ram_size = environment.get("RAM_SIZE") if environment else None
    parsed_ram = _parse_memory_size_mb(ram_size or os.environ.get("RAM_SIZE"))
    return parsed_ram or 0.0


def _read_host_meminfo_mb() -> Optional[tuple[int, int, str]]:
    """Return host-wide memory as (used_mb, total_mb, "/proc/meminfo").

    Used counts every user's processes (MemTotal - MemAvailable), so shared
    VM hosts (vmhost1/vmhost2) see other jobs that our cgroup never shows.
    """
    try:
        info = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                key, _, rest = line.partition(":")
                info[key] = int(rest.split()[0])
        total_mb = info["MemTotal"] // 1024
        return total_mb - info["MemAvailable"] // 1024, total_mb, "/proc/meminfo"
    except Exception:
        return None


def _read_local_cgroup_memory_mb() -> Optional[tuple[int, int, str]]:
    """Return (used_mb, limit_mb, source) with the least free memory.

    Compares our capped cgroup (when one exists) with host-wide /proc/meminfo:
    an uncapped cgroup, or room left in a capped one, says nothing about
    other users' jobs on a shared host.
    """
    samples = [s for s in (_read_capped_cgroup_memory_mb(), _read_host_meminfo_mb()) if s]
    if not samples:
        return None
    return min(samples, key=lambda s: s[1] - s[0])


def _read_capped_cgroup_memory_mb() -> Optional[tuple[int, int, str]]:
    """Return local cgroup memory as (used_mb, limit_mb, source), if capped."""
    try:
        with open("/proc/self/cgroup", "r", encoding="utf-8") as f:
            line = f.readline().strip()
        rel = line.split("::", 1)[-1].lstrip("/")
        node = os.path.join("/sys/fs/cgroup", rel)
        used_mb = None
        limit_mb = None
        source = node
        cur_node = node
        while cur_node and cur_node.startswith("/sys/fs/cgroup"):
            current_path = os.path.join(cur_node, "memory.current")
            max_path = os.path.join(cur_node, "memory.max")
            if used_mb is None and os.path.exists(current_path):
                try:
                    used_mb = int(open(current_path, encoding="utf-8").read()) // (
                        1024 * 1024
                    )
                    source = cur_node
                except Exception:
                    pass
            if os.path.exists(max_path):
                try:
                    raw = open(max_path, encoding="utf-8").read().strip()
                    if raw != "max":
                        limit_mb = int(raw) // (1024 * 1024)
                        break
                except Exception:
                    pass
            parent = os.path.dirname(cur_node)
            if parent == cur_node:
                break
            cur_node = parent
        if used_mb is None or not limit_mb:
            return None
        return used_mb, limit_mb, source
    except Exception:
        return None


def _read_remote_host_memory_mb(
    ssh_host: str,
    ssh_base: list[str],
) -> Optional[tuple[int, int, str]]:
    """Return remote host memory as (used_mb, total_mb, source), if available.

    monitor_host_probe uses Slurm cgroup memory.current when available; otherwise
    it falls back to user RSS plus user-owned /dev/shm allocation.
    """
    try:
        proc = subprocess.run(
            [
                *ssh_base,
                "-o",
                f"ConnectTimeout={REMOTE_SSH_CONNECT_TIMEOUT_SEC}",
                ssh_host,
                "python3",
                str(_MONITOR_HOST_PROBE_SCRIPT),
            ],
            capture_output=True,
            text=True,
            timeout=max(15, REMOTE_SSH_CONNECT_TIMEOUT_SEC + 5),
        )
    except subprocess.TimeoutExpired:
        logger.warning("Remote launch pressure probe timed out on %s", ssh_host)
        return None
    except Exception as exc:
        logger.debug("Remote launch pressure probe failed on %s: %s", ssh_host, exc)
        return None

    raw = (proc.stdout or "").strip()
    if proc.returncode != 0 or not raw:
        detail = (proc.stderr or raw or f"ssh returned {proc.returncode}").strip()
        logger.debug(
            "Remote launch pressure probe unavailable on %s: %s",
            ssh_host,
            detail[:300],
        )
        return None

    try:
        info = json.loads(raw.splitlines()[-1])
        used_bytes = int(info.get("ram_used_bytes") or 0)
        total_bytes = int(info.get("ram_total_bytes") or 0)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.debug(
            "Remote launch pressure probe returned unparsable data on %s: %s",
            ssh_host,
            exc,
        )
        return None

    if total_bytes <= 0:
        return None

    used_source = info.get("ram_used_source") or "unknown"
    total_source = info.get("ram_total_source") or "unknown"
    shm_bytes = int(info.get("ram_shm_used_bytes") or 0)
    source = f"monitor_host_probe:{used_source}/{total_source}"
    if shm_bytes:
        source += f", dev_shm={shm_bytes // (1024 * 1024)}MB"
    return used_bytes // (1024 * 1024), total_bytes // (1024 * 1024), source


def _read_singularity_host_vm_count(
    ssh_host: Optional[str],
    ssh_base: Optional[list[str]] = None,
) -> Optional[int]:
    """Return the number of user-owned QEMU VMs on the Singularity launch host."""
    normalized = (ssh_host or "").strip().lower()
    is_local = not normalized or normalized in ("local", "localhost", "127.0.0.1")
    try:
        if is_local:
            cmd = ["bash", "-c", _QEMU_VM_COUNT_CMD]
        else:
            cmd = [
                *(ssh_base or ["ssh", "-o", "BatchMode=yes"]),
                "-o",
                f"ConnectTimeout={REMOTE_SSH_CONNECT_TIMEOUT_SEC}",
                ssh_host,
                _QEMU_VM_COUNT_CMD,
            ]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            logger.debug(
                "Singularity VM count probe failed on %s: %s",
                ssh_host or "local",
                detail[:300],
            )
            return None
        return int((result.stdout or "0").strip() or "0")
    except Exception as exc:
        logger.debug(
            "Singularity VM count probe unavailable on %s: %s",
            ssh_host or "local",
            exc,
        )
        return None


class LaunchMixin:
    """Prepare per-instance files and start local or remote Singularity VMs."""

    def _schedule_vm_self_destruct(self):
        """Schedule the VM to kill itself after VM_TIMEOUT_SECONDS.

        For **remote** VMs: runs a detached ``nohup`` process on the remote host
        that sleeps then kills the process tree recorded in the PID file.
        For **local** VMs: spawns a detached subprocess that sleeps then kills
        the Singularity process group.

        The timer lives on the host where QEMU runs, so it survives Python
        crashes, Ctrl-C, and SSH disconnects.
        """
        if self._vm_timeout <= 0:
            return

        if self._remote_vm_host and self._remote_instance_base:
            # Remote: SSH + nohup so it survives the SSH tunnel dying.
            pidfile = f"{self._remote_instance_base}/pid"
            # Kill the process tree rooted at the PID in the pidfile, then
            # also pkill any qemu processes associated with this instance.
            kill_script = (
                f"sleep {self._vm_timeout} && "
                f"if [ -f {shlex.quote(pidfile)} ]; then "
                f"  kill -- -$(cat {shlex.quote(pidfile)}) 2>/dev/null; "
                f"  kill $(cat {shlex.quote(pidfile)}) 2>/dev/null; "
                f"fi && "
                f"pkill -f {shlex.quote(self._remote_instance_base)} 2>/dev/null"
            )
            try:
                subprocess.Popen(
                    [
                        *self._ssh_base(),
                        "-o",
                        f"ConnectTimeout={REMOTE_SSH_CONNECT_TIMEOUT_SEC}",
                        self._remote_vm_host,
                        f"nohup bash -c {shlex.quote(kill_script)} </dev/null >/dev/null 2>&1 &",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,  # detach so zombie children don't block worker exit
                )
                logger.info(
                    "VM self-destruct scheduled on remote %s in %d seconds (%.1f minutes)",
                    self._remote_vm_host,
                    self._vm_timeout,
                    self._vm_timeout / 60.0,
                )
            except Exception as e:
                logger.warning("Failed to schedule remote VM self-destruct: %s", e)
        elif self._process is not None:
            # Local: spawn a detached subprocess that sleeps then kills
            # the Singularity process group.
            pid = self._process.pid
            kill_script = (
                f"sleep {self._vm_timeout} && "
                f"kill -- -{pid} 2>/dev/null; "
                f"kill {pid} 2>/dev/null"
            )
            try:
                subprocess.Popen(
                    ["bash", "-c", kill_script],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,  # detach from parent process group
                )
                logger.info(
                    "VM self-destruct scheduled locally in %d seconds (%.1f minutes) for pid %d",
                    self._vm_timeout,
                    self._vm_timeout / 60.0,
                    pid,
                )
            except Exception as e:
                logger.warning("Failed to schedule local VM self-destruct: %s", e)

    def _prepare_sif_image(self, singularity_bin: str, vm_dir: Path) -> None:
        sif_cache_dir_str = os.environ.get(SIF_CACHE_DIR_ENV)
        sif_cache_dir = (
            Path(sif_cache_dir_str)
            if sif_cache_dir_str
            else vm_dir / ".singularity-sif-cache"
        )
        self._sif_image_path = _ensure_sif_cached(singularity_bin, sif_cache_dir)

    def _prepare_instance_roots(self, vm_dir: Path) -> tuple[Path, Path, Path]:
        local_base = _local_overlay_base()
        if local_base:
            local_base_path = Path(local_base)
            storage_root = local_base_path / "storage"
            overlays_root = local_base_path / "overlays"
        else:
            storage_root = vm_dir / ".singularity-storage"
            overlays_root = vm_dir / ".singularity-overlays"
        overrides_root = vm_dir / ".singularity-overrides"
        for path in (storage_root, overlays_root, overrides_root):
            path.mkdir(parents=True, exist_ok=True)
        return storage_root, overlays_root, overrides_root

    def _sweep_orphaned_remote_instances(self) -> None:
        """Best-effort removal of orphaned instance dirs on the remote VM host.

        Instance dirs on the remote host live directly under ``_local_overlay_base()``
        and are named ``instance-{ts}-{pid}`` where pid is the *local* Python worker.
        If that local PID is dead, the dir is orphaned.
        """
        if not self._remote_vm_host:
            return

        remote_roots: list[str] = []
        remote_base = _local_overlay_base()
        if remote_base:
            remote_roots.append(remote_base.rstrip("/"))
        qmp_vmstate_root = _qmp_vmstate_sweep_root()
        if qmp_vmstate_root is not None:
            remote_roots.append(str(qmp_vmstate_root).rstrip("/"))
        remote_roots = list(dict.fromkeys(remote_roots))
        if not remote_roots:
            return

        pending_roots = []
        for remote_root in remote_roots:
            remote_key = f"remote:{self._remote_vm_host}:{remote_root}"
            if remote_key in _orphan_swept_bases:
                continue
            _orphan_swept_bases.add(remote_key)
            pending_roots.append(remote_root)
        if not pending_roots:
            return

        # In production, start_emulator has already recorded the VM image. Unit
        # harnesses that call this helper directly retain the old no-lease path.
        vm_image_path = getattr(self, "_vm_image_path", None)
        lease = None
        if vm_image_path:
            lock_root = Path(vm_image_path).parent / ".singularity-overrides"
            lease = _try_acquire_orphan_sweep_lease(
                lock_root,
                f"remote:{self._remote_vm_host}:{'|'.join(pending_roots)}",
            )
            if lease is None:
                logger.debug(
                    "Remote orphan sweep already handled for %s; skipping",
                    self._remote_vm_host,
                )
                return

        try:
            for remote_root in pending_roots:
                try:
                    r = self._ssh_run(
                        [
                            *self._ssh_base(),
                            "-o",
                            f"ConnectTimeout={REMOTE_SSH_CONNECT_TIMEOUT_SEC}",
                            self._remote_vm_host,
                            f"ls -1 {shlex.quote(remote_root)}/ 2>/dev/null",
                        ],
                        timeout=30,
                        context="orphan sweep ls",
                    )
                    if r.returncode != 0:
                        continue

                    now = time.time()
                    to_remove: list[tuple[str, int, float]] = []
                    for name in r.stdout.strip().splitlines():
                        name = name.strip()
                        if not name.startswith("instance-"):
                            continue
                        parts = name.split("-")
                        if len(parts) != 3:
                            continue
                        try:
                            ts = int(parts[1])
                            pid = int(parts[2])
                        except ValueError:
                            continue
                        if now - ts < _ORPHAN_GRACE_SEC:
                            continue
                        to_remove.append((name, pid, now - ts))

                    for name, pid, age in to_remove:
                        remote_path = f"{remote_root}/{name}"
                        guard_script = _remote_orphan_guard_script(remote_path)
                        rm_result = self._ssh_run(
                            [
                                *self._ssh_base(),
                                self._remote_vm_host,
                                "bash -c " + shlex.quote(guard_script),
                            ],
                            timeout=120,
                            context="orphan sweep guarded rm",
                        )
                        if rm_result.returncode == 0:
                            logger.info(
                                "Orphan sweep (remote %s): removed %s/%s "
                                "(dead PID %d, age %.0fs)",
                                self._remote_vm_host,
                                remote_root,
                                name,
                                pid,
                                age,
                            )
                        elif rm_result.returncode == 20:
                            logger.info(
                                "Orphan sweep (remote %s): preserving %s because a "
                                "live process references it",
                                self._remote_vm_host,
                                remote_path,
                            )
                        else:
                            logger.warning(
                                "Remote orphan sweep guarded rm refused %s on %s "
                                "(rc=%s): %s",
                                remote_path,
                                self._remote_vm_host,
                                rm_result.returncode,
                                (rm_result.stderr or rm_result.stdout or "").strip()[
                                    :500
                                ],
                            )
                except Exception as exc:
                    logger.warning(
                        "Remote orphan sweep failed on %s: %s",
                        self._remote_vm_host,
                        exc,
                    )
        finally:
            if lease is not None:
                _finish_orphan_sweep_lease(lease)

    def _provider_support_files(self) -> dict[str, Path]:
        provider_dir = Path(os.path.dirname(__file__))
        return {
            "nginx_template": provider_dir / "nginx-web.conf",
            "reset": provider_dir / "reset.sh",
            "boot": provider_dir / "boot.sh",
            "network": provider_dir / "network.sh",
            "config": provider_dir / "config.sh",
            "display": provider_dir / "display.sh",
        }

    def _write_nginx_override(
        self,
        nginx_template: Path,
        nginx_override: Path,
        launch_ports: dict[str, int],
    ) -> None:
        if not nginx_template.is_file():
            return
        text = nginx_template.read_text()
        text = text.replace("listen 8080;", f"listen {launch_ports['vlc']};")
        text = text.replace(
            "listen 8006 default_server;",
            f"listen {launch_ports['vnc']} default_server;",
        )
        text = text.replace(
            "proxy_pass http://127.0.0.1:5700/;",
            f"proxy_pass http://127.0.0.1:{launch_ports['websocket']}/;",
        )
        nginx_override.write_text(text)

    def _prepare_instance_layout(
        self,
        storage_root: Path,
        overlays_root: Path,
        overrides_root: Path,
        nginx_template: Path,
        launch_ports: dict[str, int],
    ) -> None:
        instance_id = f"instance-{int(time.time())}-{os.getpid()}"
        instance_dir = overrides_root / instance_id
        instance_dir.mkdir(parents=True, exist_ok=True)
        self._instance_dir = instance_dir
        self._qmp_vmstate_dir = f"{qmp_vmstate_root()}/{instance_id}"

        if self._remote_vm_host:
            # Honor SINGULARITY_LOCAL_OVERLAY_BASE on the remote host too so
            # savevm/loadvm storage lands on tmpfs (e.g. /dev/shm) instead of
            # the remote box's /tmp disk. Previously this branch hardcoded
            # /tmp, silently disabling tmpfs for remote-VM runs.
            remote_base_dir = _local_overlay_base()
            if remote_base_dir:
                self._remote_instance_base = f"{remote_base_dir}/{instance_id}"
            else:
                self._remote_instance_base = f"/tmp/osworld-singularity-{instance_id}"
            self._overlay_dir = None
            self._storage_dir = None
        else:
            self._remote_instance_base = None
            overlay_dir = overlays_root / instance_id
            overlay_dir.mkdir(parents=True, exist_ok=True)
            self._overlay_dir = str(overlay_dir)
            storage_dir = storage_root / instance_id
            storage_dir.mkdir(parents=True, exist_ok=True)
            self._storage_dir = str(storage_dir)

        self._write_nginx_override(
            nginx_template,
            instance_dir / "nginx-web.conf",
            launch_ports,
        )

    def _nginx_override_path(self) -> Path:
        if self._instance_dir is None:
            raise RuntimeError(
                "Missing Singularity instance dir; cannot bind nginx override."
            )
        return self._instance_dir / "nginx-web.conf"

    def _ensure_nginx_override(
        self,
        nginx_template: Path,
        launch_ports: dict[str, int],
    ) -> Path:
        nginx_override = self._nginx_override_path()
        if not nginx_override.is_file():
            if not nginx_template.is_file():
                raise RuntimeError(f"Missing nginx override template: {nginx_template}")
            nginx_override.parent.mkdir(parents=True, exist_ok=True)
            self._write_nginx_override(
                nginx_template,
                nginx_override,
                launch_ports,
            )
        if not nginx_override.is_file():
            raise RuntimeError(
                f"Missing generated nginx override: {nginx_override}. Refusing "
                "to launch because the image default nginx config binds port 80."
            )
        return nginx_override

    def _write_reflink_clone_metadata(self, info: dict[str, object]) -> None:
        self._reflink_clone_info = info
        instance_dir = getattr(self, "_instance_dir", None)
        if not instance_dir:
            return
        try:
            path = Path(instance_dir) / "reflink_clone.json"
            path.write_text(json.dumps(info, indent=2, sort_keys=True) + "\n")
        except OSError as exc:
            logger.debug("Could not write reflink clone metadata: %s", exc)

    def _remote_filesystem_type(self, path: str) -> str:
        try:
            result = self._ssh_run(
                [
                    *self._ssh_base(),
                    self._remote_vm_host,
                    f"stat -f -c %T {shlex.quote(path)}",
                ],
                timeout=10,
                context="reflink clone filesystem probe",
            )
        except Exception as exc:
            return f"unknown:{exc}"
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            return f"unknown:{detail}" if detail else "unknown"
        return (result.stdout or "").strip() or "unknown"

    def _reflink_clone_timeout_seconds(self) -> int:
        return _env_timeout_seconds(_REFLINK_CLONE_TIMEOUT_ENV, 300)

    def _prepare_local_reflink_clone(self, path_to_vm: str) -> str:
        if not self._storage_dir:
            raise SingularityReflinkCloneError(
                "SINGULARITY_VM_REFLINK_CLONE=1 requires a local storage dir."
            )

        clone_path = Path(self._storage_dir) / "System.qcow2"
        source_fs = _local_filesystem_type(path_to_vm)
        dest_fs = _local_filesystem_type(clone_path.parent)
        info: dict[str, object] = {
            "enabled": True,
            "mode": "reflink",
            "host": "local",
            "source": path_to_vm,
            "clone_path": str(clone_path),
            "source_fs": source_fs,
            "dest_fs": dest_fs,
        }
        logger.info(
            "Singularity reflink clone preflight: source=%s source_fs=%s "
            "dest=%s dest_fs=%s",
            path_to_vm,
            source_fs,
            clone_path,
            dest_fs,
        )

        try:
            clone_path.unlink(missing_ok=True)
            started = time.time()
            result = subprocess.run(
                [
                    "cp",
                    "--reflink=always",
                    "--sparse=auto",
                    path_to_vm,
                    str(clone_path),
                ],
                capture_output=True,
                text=True,
                timeout=self._reflink_clone_timeout_seconds(),
            )
            elapsed = time.time() - started
        except Exception as exc:
            info["error"] = str(exc)
            self._write_reflink_clone_metadata(info)
            raise SingularityReflinkCloneError(
                "SINGULARITY_VM_REFLINK_CLONE=1 failed before VM launch: "
                f"source={path_to_vm} source_fs={source_fs} "
                f"dest={clone_path} dest_fs={dest_fs}: {exc}"
            ) from exc

        info["elapsed_s"] = elapsed
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            info["error"] = detail or f"cp returned {result.returncode}"
            self._write_reflink_clone_metadata(info)
            raise SingularityReflinkCloneError(
                "SINGULARITY_VM_REFLINK_CLONE=1 failed before VM launch: "
                f"source={path_to_vm} source_fs={source_fs} "
                f"dest={clone_path} dest_fs={dest_fs}: "
                f"{detail or f'cp returned {result.returncode}'}"
            )

        self._reflink_clone_path = str(clone_path)
        self._write_reflink_clone_metadata(info)
        logger.info(
            "Singularity reflink clone ready in %.3fs: %s -> %s",
            elapsed,
            path_to_vm,
            clone_path,
        )
        return str(clone_path)

    def _prepare_remote_reflink_clone(self, path_to_vm: str) -> str:
        if not self._remote_instance_base:
            raise SingularityReflinkCloneError(
                "SINGULARITY_VM_REFLINK_CLONE=1 requires a remote instance dir."
            )

        clone_path = f"{self._remote_instance_base}/storage/System.qcow2"
        dest_dir = f"{self._remote_instance_base}/storage"
        source_fs = self._remote_filesystem_type(path_to_vm)
        dest_fs = self._remote_filesystem_type(dest_dir)
        info: dict[str, object] = {
            "enabled": True,
            "mode": "reflink",
            "host": self._remote_vm_host,
            "source": path_to_vm,
            "clone_path": clone_path,
            "source_fs": source_fs,
            "dest_fs": dest_fs,
        }
        logger.info(
            "Singularity reflink clone preflight on %s: source=%s source_fs=%s "
            "dest=%s dest_fs=%s",
            self._remote_vm_host,
            path_to_vm,
            source_fs,
            clone_path,
            dest_fs,
        )

        command = (
            f"rm -f {shlex.quote(clone_path)} && "
            f"cp --reflink=always --sparse=auto "
            f"{shlex.quote(path_to_vm)} {shlex.quote(clone_path)}"
        )
        started = time.time()
        try:
            result = self._ssh_run(
                [*self._ssh_base(), self._remote_vm_host, command],
                timeout=self._reflink_clone_timeout_seconds(),
                context="reflink clone qcow2",
            )
            elapsed = time.time() - started
        except Exception as exc:
            info["error"] = str(exc)
            self._write_reflink_clone_metadata(info)
            raise SingularityReflinkCloneError(
                "SINGULARITY_VM_REFLINK_CLONE=1 failed before remote VM launch: "
                f"host={self._remote_vm_host} source={path_to_vm} "
                f"source_fs={source_fs} dest={clone_path} dest_fs={dest_fs}: {exc}"
            ) from exc

        info["elapsed_s"] = elapsed
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            info["error"] = detail or f"ssh cp returned {result.returncode}"
            self._write_reflink_clone_metadata(info)
            raise SingularityReflinkCloneError(
                "SINGULARITY_VM_REFLINK_CLONE=1 failed before remote VM launch: "
                f"host={self._remote_vm_host} source={path_to_vm} "
                f"source_fs={source_fs} dest={clone_path} dest_fs={dest_fs}: "
                f"{detail or f'ssh cp returned {result.returncode}'}"
            )

        self._reflink_clone_path = clone_path
        self._write_reflink_clone_metadata(info)
        logger.info(
            "Singularity reflink clone ready on %s in %.3fs: %s -> %s",
            self._remote_vm_host,
            elapsed,
            path_to_vm,
            clone_path,
        )
        return clone_path

    def _prepare_vm_bind_specs_for_launch(
        self,
        path_to_vm: str,
        default_bind_specs: list[str],
    ) -> list[str]:
        if not _env_flag(_REFLINK_CLONE_ENV, False):
            self._reflink_clone_path = None
            self._reflink_clone_info = {"enabled": False}
            return default_bind_specs

        if self._remote_vm_host:
            clone_path = self._prepare_remote_reflink_clone(path_to_vm)
        else:
            clone_path = self._prepare_local_reflink_clone(path_to_vm)

        return [
            *_vm_image_backing_bind_specs(path_to_vm),
            f"{clone_path}:/System.qcow2:ro",
        ]

    def start_emulator(
        self,
        path_to_vm: str,
        headless: bool,
        os_type: str,
        on_launch_accepted=None,
    ):
        """Start a new Singularity container (new VM). Does not reuse an existing container."""
        path_to_vm = os.path.abspath(os.path.expanduser(path_to_vm))
        if not os.path.isfile(path_to_vm):
            raise FileNotFoundError(f"VM image not found: {path_to_vm}")
        self._vm_image_path = path_to_vm

        singularity_bin = os.environ.get("SINGULARITY_BIN", "singularity")
        default_bind_specs = _vm_image_bind_specs(path_to_vm)
        vm_dir = Path(path_to_vm).parent
        self._prepare_sif_image(singularity_bin, vm_dir)
        storage_root, overlays_root, overrides_root = self._prepare_instance_roots(
            vm_dir
        )

        # Sweep orphaned instance dirs once per overlay base per process and,
        # under multi-worker startup, once per host/base across processes.
        # Reclaims leaked dirs from workers that were OOM-killed / SIGKILL'd
        # before reaching env.close().
        base_key = str(overlays_root.parent)
        if base_key not in _orphan_swept_bases:
            _orphan_swept_bases.add(base_key)
            local_host = socket.gethostname().split(".", 1)[0].lower()
            lease = _try_acquire_orphan_sweep_lease(
                overrides_root,
                f"local:{local_host}:{base_key}",
            )
            if lease is not None:
                try:
                    sweep_roots = [overlays_root, storage_root, overrides_root]
                    qmp_vmstate_root = _qmp_vmstate_sweep_root()
                    if qmp_vmstate_root is not None:
                        sweep_roots.append(qmp_vmstate_root)
                    swept = _sweep_orphaned_instance_dirs(*sweep_roots)
                    if swept:
                        logger.info(
                            "Startup orphan sweep: removed %d orphaned dir(s) under %s",
                            swept,
                            base_key,
                        )
                finally:
                    _finish_orphan_sweep_lease(lease)

        if self._remote_vm_host:
            self._sweep_orphaned_remote_instances()

        support_files = self._provider_support_files()
        launch_ports = self._reserve_instance_resources(
            storage_root,
            overlays_root,
            overrides_root,
            support_files["nginx_template"],
        )

        max_boot_attempts = 2
        for attempt in range(1, max_boot_attempts + 1):
            try:
                if self._remote_vm_host:
                    self._setup_remote_instance_dir()
                self._wait_for_singularity_launch_headroom()
                bind_specs = self._prepare_vm_bind_specs_for_launch(
                    path_to_vm,
                    default_bind_specs,
                )
                self._launch_and_wait(
                    singularity_bin,
                    bind_specs,
                    support_files,
                    launch_ports,
                    on_launch_accepted,
                )
                break  # success
            except SingularityLaunchPressureError:
                self._release_ports()
                self._cleanup_instance_dirs()
                raise
            except SingularityRemoteHostUnavailableError:
                self._release_ports()
                self._cleanup_instance_dirs()
                raise
            except SingularityReflinkCloneError:
                self._release_ports()
                self._cleanup_instance_dirs()
                raise
            except Exception as e:
                if attempt < max_boot_attempts:
                    logger.warning(
                        "VM boot attempt %d/%d failed (%s); "
                        "stopping container and retrying with fresh resources",
                        attempt,
                        max_boot_attempts,
                        e,
                    )
                    # Tear down the failed VM and its resources.
                    if self._remote_vm_host:
                        self._stop_remote_instance()
                    else:
                        self._stop_container_process()
                        self._kill_lingering_local_vm_processes()
                    self._cleanup_instance_dirs()
                    self._release_ports()
                    # Re-reserve fresh ports and instance dirs for retry
                    launch_ports = self._reserve_instance_resources(
                        storage_root,
                        overlays_root,
                        overrides_root,
                        support_files["nginx_template"],
                    )
                else:
                    logger.warning(
                        "VM startup failed after %d attempts; "
                        "releasing %d reserved ports and cleaning instance dirs",
                        max_boot_attempts,
                        len(self._allocated_ports),
                    )
                    if self._remote_vm_host:
                        self._stop_remote_instance()
                    else:
                        self._stop_container_process()
                        self._kill_lingering_local_vm_processes()
                    self._release_ports()
                    self._cleanup_instance_dirs()
                    raise

    def _wait_for_singularity_launch_headroom(self) -> None:
        """Throttle VM cold boots when the launch host memory is nearly full."""
        max_pct = _env_float("SINGULARITY_LAUNCH_MAX_CGROUP_MEM_PCT", 90.0)
        min_free_mb = _env_float("SINGULARITY_LAUNCH_MIN_FREE_MB", 8192.0)
        timeout_s = max(
            0.0, _env_float("SINGULARITY_LAUNCH_PRESSURE_TIMEOUT_S", 1800.0)
        )
        interval_s = max(1.0, _env_float("SINGULARITY_LAUNCH_PRESSURE_POLL_S", 10.0))
        if max_pct <= 0 and min_free_mb <= 0:
            return

        projected_vm_mb = _projected_vm_memory_mb(
            getattr(self, "environment", {}) or {}
        )
        start = time.time()
        last_log = 0.0
        host_label = self._remote_vm_host or "local"
        last_summary = f"{host_label} memory unavailable"
        while True:
            if self._remote_vm_host:
                sample = _read_remote_host_memory_mb(
                    self._remote_vm_host,
                    self._ssh_base(),
                )
            else:
                sample = _read_local_cgroup_memory_mb()
            if sample is None:
                logger.debug(
                    "Singularity launch pressure check skipped: %s memory unavailable",
                    host_label,
                )
                return

            used_mb, limit_mb, source = sample
            free_mb = max(0, limit_mb - used_mb)
            used_pct = (used_mb / limit_mb) * 100.0 if limit_mb else 0.0
            projected_used_mb = used_mb + projected_vm_mb
            projected_free_mb = max(0.0, limit_mb - projected_used_mb)
            projected_used_pct = (
                (projected_used_mb / limit_mb) * 100.0 if limit_mb else 0.0
            )
            active_vm_count = _read_singularity_host_vm_count(
                self._remote_vm_host,
                self._ssh_base() if self._remote_vm_host else None,
            )
            active_vms = (
                str(active_vm_count) if active_vm_count is not None else "unknown"
            )
            last_summary = (
                f"{host_label} memory {used_mb}/{limit_mb}MB "
                f"(active_vms={active_vms}, {used_pct:.1f}% used, {free_mb}MB free; "
                f"projected after next VM: {projected_used_mb:.0f}/{limit_mb}MB, "
                f"{projected_used_pct:.1f}% used, {projected_free_mb:.0f}MB free; "
                f"vm_estimate={projected_vm_mb:.0f}MB, source={source})"
            )
            pressure_high = False
            reasons = []
            if max_pct > 0 and used_pct >= max_pct:
                pressure_high = True
                reasons.append(f"used_pct {used_pct:.1f} >= {max_pct:.1f}")
            if max_pct > 0 and projected_vm_mb > 0 and projected_used_pct >= max_pct:
                pressure_high = True
                reasons.append(
                    f"projected_used_pct {projected_used_pct:.1f} >= {max_pct:.1f}"
                )
            if min_free_mb > 0 and free_mb < min_free_mb:
                pressure_high = True
                reasons.append(f"free_mb {free_mb} < {min_free_mb:.0f}")
            if (
                min_free_mb > 0
                and projected_vm_mb > 0
                and projected_free_mb < min_free_mb
            ):
                pressure_high = True
                reasons.append(
                    f"projected_free_mb {projected_free_mb:.0f} < {min_free_mb:.0f}"
                )
            if not pressure_high:
                if last_log:
                    logger.info(
                        "Singularity VM launch pressure cleared: %s", last_summary
                    )
                return

            elapsed = time.time() - start
            if elapsed >= timeout_s:
                raise SingularityLaunchPressureError(
                    f"Singularity VM launch pressure remains high on {host_label} after "
                    f"{elapsed:.1f}s: {last_summary}; reasons={', '.join(reasons)}. "
                    "Reduce num_envs/providers for this host or raise "
                    "SINGULARITY_LAUNCH_MAX_CGROUP_MEM_PCT if this is intentional."
                )

            now = time.time()
            if last_log == 0.0 or now - last_log >= 30.0:
                logger.warning(
                    "Waiting to launch Singularity VM on %s: %s; reasons=%s",
                    host_label,
                    last_summary,
                    ", ".join(reasons),
                )
                last_log = now
            time.sleep(min(interval_s, max(0.0, timeout_s - elapsed)))

    def _ensure_local_kvm_available(self) -> None:
        if self._remote_vm_host:
            return
        if os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.W_OK):
            return
        raise RuntimeError(
            "KVM is required for Singularity VMs, but local /dev/kvm is "
            "missing or not writable."
        )

    def _build_singularity_command(
        self,
        singularity_bin: str,
        bind_specs: list[str] | str,
        support_files: dict[str, Path],
    ) -> list[str]:
        if self._remote_instance_base:
            overlay_path = f"{self._remote_instance_base}/overlay"
            storage_bind = f"{self._remote_instance_base}/storage:/storage"
        else:
            overlay_path = self._overlay_dir
            storage_bind = f"{self._storage_dir}:/storage"

        cmd = [
            singularity_bin,
            "run",
            "--overlay",
            overlay_path,
            "--bind",
            storage_bind,
        ]
        nginx_override = self._nginx_override_path()
        if not nginx_override.is_file():
            raise RuntimeError(
                f"Missing generated nginx override: {nginx_override}. Refusing "
                "to launch because the image default nginx config binds port 80."
            )
        cmd.extend(
            [
                "--bind",
                f"{nginx_override}:/etc/nginx/sites-enabled/web.conf:ro",
            ]
        )
        bind_targets = {
            "reset": "/run/reset.sh",
            "boot": "/run/boot.sh",
            "network": "/run/network.sh",
            "config": "/run/config.sh",
            "display": "/run/display.sh",
        }
        for name, target in bind_targets.items():
            _append_bind_if_file(cmd, support_files[name], target)
        if isinstance(bind_specs, str):
            bind_specs = [bind_specs]
        for bind_spec in bind_specs:
            cmd.extend(["--bind", bind_spec])
        self._ensure_local_kvm_available()
        cmd.append(self._sif_image_path)
        return cmd

    def _build_launch_env(self, launch_ports: dict[str, int]) -> dict[str, str]:
        env = os.environ.copy()
        env.update(self.environment)
        for key, value in self.environment.items():
            _export_to_singularity_env(env, key, value)
        # Names the launching host, so the stale-VM check there (and only
        # there) may kill this VM once no worker owns it (orphan_cleanup.py).
        env[MANAGED_VM_ENV] = socket.gethostname()
        run_session_id = (os.environ.get("OSWORLD_RUN_SESSION_ID") or "").strip()
        if run_session_id:
            _export_to_singularity_env(
                env,
                "OSWORLD_RUN_SESSION_ID",
                run_session_id,
            )

        host_vars = {
            "HOST_SERVER_PORT": str(launch_ports["server"]),
            "HOST_VNC_PORT": str(launch_ports["vnc"]),
            "HOST_VNC_DISPLAY": str(max(0, launch_ports["vnc"] - 5900)),
            "HOST_CHROME_PORT": str(launch_ports["chromium"]),
            "HOST_VLC_PORT": str(launch_ports["vlc"]),
            "HOST_MONITOR_PORT": str(launch_ports["monitor"]),
            "HOST_QMP_PORT": str(launch_ports["qmp"]),
            "HOST_WEBSOCKET_PORT": str(launch_ports["websocket"]),
            "HOST_SSH_PORT": str(launch_ports["ssh"]),
            "HOST_RDP_PORT": str(launch_ports["rdp"]),
            "OSWORLD_GT_ROLLOUT_ACTIVE": "1" if qga_allowed_for_current_mode() else "0",
            "OSWORLD_ENABLE_QGA": os.environ.get("OSWORLD_ENABLE_QGA", "0")
            if qga_allowed_for_current_mode()
            else "0",
            "OSWORLD_QEMU_DISK_CACHE": os.environ.get(
                "OSWORLD_QEMU_DISK_CACHE", "auto"
            ),
            "DISPLAY": "web",
            "ENABLE_SNAPSHOTS": os.environ.get("ENABLE_SNAPSHOTS", ""),
            # When snapshots are enabled, data disk must be qcow2 (raw can't hold snapshots)
            "DISK_FMT": "qcow2"
            if os.environ.get("ENABLE_SNAPSHOTS", "") in ("1", "Y", "y")
            else "",
        }
        # QGA host port only when the QGA device is actually wired (gt_rollout);
        # the app REST port (guest 8000) only for ScienceBoard. Both are absent
        # from launch_ports otherwise (see PortAllocationMixin._next_instance_ports).
        if launch_ports.get("qga"):
            host_vars["HOST_QGA_PORT"] = str(launch_ports["qga"])
        if launch_ports.get("app"):
            host_vars["HOST_APP_PORT"] = str(launch_ports["app"])
        if os.environ.get("OSWORLD_QMP_VMSTATE_SHM", "").strip().lower() in {
            "1",
            "y",
            "yes",
            "true",
            "on",
        }:
            vmstate_dir = os.environ.get("OSWORLD_QMP_VMSTATE_DIR", "").strip()
            if not vmstate_dir:
                vmstate_dir = getattr(self, "_qmp_vmstate_dir", None) or (
                    f"{qmp_vmstate_root()}/"
                    f"instance-{os.getpid()}-{launch_ports['qmp']}"
                )
                self._qmp_vmstate_dir = vmstate_dir
            host_vars["OSWORLD_QMP_VMSTATE_SHM"] = "1"
            host_vars["OSWORLD_QMP_VMSTATE_DIR"] = vmstate_dir
            if os.environ.get("OSWORLD_QMP_VMSTATE_ROOT", "").strip():
                # config.sh opens the vmstate node with cache.direct=on on a reflink root.
                host_vars["OSWORLD_QMP_VMSTATE_ROOT"] = os.environ["OSWORLD_QMP_VMSTATE_ROOT"].strip()
            host_vars["OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE"] = os.environ.get(
                "OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE",
                "osworld-vmstate",
            )
            if os.environ.get("OSWORLD_QMP_VMSTATE_SIZE"):
                host_vars["OSWORLD_QMP_VMSTATE_SIZE"] = os.environ[
                    "OSWORLD_QMP_VMSTATE_SIZE"
                ]
        for key, value in host_vars.items():
            _export_to_singularity_env(env, key, value)
        return env

    def _start_vm_process(
        self, cmd: list[str], env: dict[str, str], vm_host: str
    ) -> None:
        if self._remote_vm_host:
            self._launch_remote(cmd, env)
            return
        logger.info(
            "Starting Singularity container on host=%s: %s",
            vm_host,
            " ".join(cmd),
        )
        instance_name = Path(str(getattr(self, "_instance_dir", "main"))).name
        stderr_path = qemu_stderr_path("main", instance_name)
        status_path = qemu_status_path("main", instance_name)
        stderr_file = None
        if stderr_path is not None:
            try:
                stderr_path.parent.mkdir(parents=True, exist_ok=True)
                stderr_file = stderr_path.open("ab", buffering=0)
                self._qemu_stderr_path = str(stderr_path)
                self._qemu_status_path = str(status_path) if status_path else None
                self._qemu_stderr_file = stderr_file
            except OSError as exc:
                logger.warning(
                    "Could not persist main QEMU stderr at %s: %s", stderr_path, exc
                )
                stderr_file = None
        try:
            self._process = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file if stderr_file is not None else subprocess.PIPE,
                start_new_session=True,
            )
        except Exception:
            if stderr_file is not None:
                stderr_file.close()
                self._qemu_stderr_file = None
            raise

    def _log_started_vm(self, vm_host: str, launch_ports: dict[str, int]) -> None:
        ram_size = self.environment.get("RAM_SIZE", "?")
        logger.info(
            "Started Singularity VM on host=%s (RAM=%s per VM) with ports - "
            "Server: %s, VNC: %s, Chrome: %s, VLC: %s, "
            "SSH: %s, RDP: %s, Monitor: %s, QMP: %s, QGA: %s, App: %s, WebSocket: %s",
            vm_host,
            ram_size,
            launch_ports["server"],
            launch_ports["vnc"],
            launch_ports["chromium"],
            launch_ports["vlc"],
            launch_ports["ssh"],
            launch_ports["rdp"],
            launch_ports["monitor"],
            launch_ports["qmp"],
            launch_ports.get("qga", "-"),
            launch_ports.get("app", "-"),
            launch_ports["websocket"],
        )

    def _launch_and_wait(
        self,
        singularity_bin: str,
        bind_specs: list[str] | str,
        support_files: dict[str, Path],
        launch_ports: dict[str, int],
        on_launch_accepted=None,
    ):
        """Build the singularity command, launch the VM, and wait for readiness."""
        self._ensure_nginx_override(support_files["nginx_template"], launch_ports)
        cmd = self._build_singularity_command(
            singularity_bin, bind_specs, support_files
        )
        env = self._build_launch_env(launch_ports)
        vm_host = self._remote_vm_host or socket.gethostname()
        self._start_vm_process(cmd, env, vm_host)
        self._log_started_vm(vm_host, launch_ports)
        if callable(on_launch_accepted):
            on_launch_accepted()
        self._wait_for_vm_ready()
        self._ensure_vm_packages()
        self._schedule_vm_self_destruct()

    def _setup_remote_instance_dir(self) -> None:
        """Create the remote instance directory via SSH (with retries)."""
        try:
            _wait_for_remote_ssh_ready(self._remote_vm_host, "remote instance setup")
        except TimeoutError as exc:
            raise SingularityRemoteHostUnavailableError(str(exc)) from exc
        mkdir_cmd = [
            *self._ssh_base(),
            "-o",
            f"ConnectTimeout={REMOTE_SSH_CONNECT_TIMEOUT_SEC}",
            self._remote_vm_host,
            "mkdir",
            "-p",
            f"{self._remote_instance_base}/storage",
            f"{self._remote_instance_base}/overlay",
        ]
        mkdir_attempt = 0
        while True:
            mkdir_attempt += 1
            try:
                r = self._ssh_run(
                    mkdir_cmd,
                    timeout=REMOTE_MKDIR_TIMEOUT_SEC,
                    context="remote instance mkdir",
                )
            except subprocess.TimeoutExpired as e:
                raise SingularityRemoteHostUnavailableError(
                    "Remote instance mkdir timed out on "
                    f"{self._remote_vm_host} after {REMOTE_MKDIR_TIMEOUT_SEC}s; "
                    "treating host as unavailable."
                ) from e
            except Exception as e:
                if mkdir_attempt < REMOTE_MKDIR_RETRIES:
                    logger.warning(
                        "Remote mkdir attempt %d/%d failed on %s: %s; retrying in %.1fs",
                        mkdir_attempt,
                        REMOTE_MKDIR_RETRIES,
                        self._remote_vm_host,
                        e,
                        REMOTE_MKDIR_RETRY_DELAY_SEC,
                    )
                    time.sleep(REMOTE_MKDIR_RETRY_DELAY_SEC)
                    continue
                logger.error("Failed to create remote instance dir: %s", e)
                raise e

            if r.returncode == 0:
                logger.info(
                    "Created remote instance dir on %s: %s",
                    self._remote_vm_host,
                    self._remote_instance_base,
                )
                break

            detail = (
                (r.stderr or "").strip()
                or (r.stdout or "").strip()
                or f"ssh returned {r.returncode}"
            )
            if mkdir_attempt < REMOTE_MKDIR_RETRIES:
                logger.warning(
                    "Remote mkdir attempt %d/%d failed on %s: %s; retrying in %.1fs",
                    mkdir_attempt,
                    REMOTE_MKDIR_RETRIES,
                    self._remote_vm_host,
                    detail[:500],
                    REMOTE_MKDIR_RETRY_DELAY_SEC,
                )
                time.sleep(REMOTE_MKDIR_RETRY_DELAY_SEC)
                continue

            raise RuntimeError(
                "Failed to create remote instance dir on "
                f"{self._remote_vm_host} after {mkdir_attempt} attempts: {detail[:800]}"
            )

    def _remote_launch_log_path(self) -> Path:
        instance_name = Path(str(self._remote_instance_base)).name
        log_root = os.environ.get("OSWORLD_QEMU_LOG_ROOT") or os.environ.get(
            "SINGULARITY_REMOTE_LAUNCH_LOG_DIR"
        )
        if log_root:
            log_dir = Path(log_root).expanduser()
        else:
            log_dir = self._instance_dir.parent / "remote-logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        path = qemu_stderr_path("main", instance_name, root=log_dir)
        return path or (log_dir / f"{instance_name}.stderr.log")

    def _write_remote_run_script(
        self,
        cmd: list[str],
        env: dict[str, str],
    ) -> tuple[Path, Path]:
        """Write the remote launcher script and return (script, log) paths."""
        # PID file so we can terminate this instance with a simple kill (no pgrep).
        env["OSWORLD_INSTANCE_PIDFILE"] = f"{self._remote_instance_base}/pid"
        log_path = self._remote_launch_log_path()
        env["OSWORLD_INSTANCE_LOGFILE"] = str(log_path)
        status_path = qemu_status_path(
            "main", Path(str(self._remote_instance_base)).name, root=log_path.parent
        )
        if status_path:
            env["OSWORLD_INSTANCE_STATUSFILE"] = str(status_path)

        script_path = self._instance_dir / "remote_run.sh"
        safe_env = {}
        for k, v in env.items():
            if not isinstance(k, str) or "\n" in str(v):
                continue
            if all(c.isalnum() or c == "_" for c in k):
                safe_env[k] = v
        script_lines = [
            "#!/usr/bin/env bash",
            "set -e",
            "",
        ]
        for k, v in safe_env.items():
            script_lines.append(f"export {k}={shlex.quote(str(v))}")
        script_lines.append("")
        command = " ".join(shlex.quote(c) for c in cmd)
        inner_script = "\n".join(
            [
                "set +e",
                'echo "$$" > "${OSWORLD_INSTANCE_PIDFILE}" 2>/dev/null || true',
                '"$@"',
                "run_rc=$?",
                "run_signal=null",
                '[ "${run_rc}" -ge 128 ] && run_signal=$((run_rc-128))',
                'run_ts="$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ 2>/dev/null || date -u +%Y-%m-%dT%H:%M:%SZ)"',
                'run_host="$(hostname 2>/dev/null || printf unknown)"',
                'printf \'{"timestamp":"%s","role":"main","pid":%s,"returncode":%s,"signal":%s,"host":"%s","qmp":%s}\\n\' "$run_ts" "$$" "$run_rc" "$run_signal" "$run_host" "${HOST_QMP_PORT:-null}" > "${OSWORLD_INSTANCE_STATUSFILE:-/dev/null}" 2>/dev/null || true',
                'exit "${run_rc}"',
            ]
        )
        script_lines.extend(
            [
                'mkdir -p "$(dirname "${OSWORLD_INSTANCE_LOGFILE}")"',
                ': > "${OSWORLD_INSTANCE_LOGFILE}"',
                "{",
                '  echo "remote_run started at $(date -Is)"',
                '  echo "host=$(hostname -f 2>/dev/null || hostname)"',
                '  echo "pidfile=${OSWORLD_INSTANCE_PIDFILE}"',
                "  printf '%s\\n' " + shlex.quote("command=" + command),
                '} >> "${OSWORLD_INSTANCE_LOGFILE}" 2>&1',
                "",
                "setsid bash -c "
                + shlex.quote(inner_script)
                + " osworld-remote-vm "
                + command
                + ' </dev/null >> "${OSWORLD_INSTANCE_LOGFILE}" 2>&1 &',
                "launcher_pid=$!",
                'disown "${launcher_pid}" 2>/dev/null || true',
                "",
                "deadline=$((SECONDS + 5))",
                'while [ ! -s "${OSWORLD_INSTANCE_PIDFILE}" ] '
                '&& [ "${SECONDS}" -lt "${deadline}" ]; do',
                "  sleep 0.05",
                "done",
                'if [ ! -s "${OSWORLD_INSTANCE_PIDFILE}" ]; then',
                '  echo "remote VM did not write pidfile" >&2',
                '  tail -n 80 "${OSWORLD_INSTANCE_LOGFILE}" >&2 || true',
                "  exit 1",
                "fi",
                'vm_pid="$(cat "${OSWORLD_INSTANCE_PIDFILE}" 2>/dev/null || true)"',
                'if [ -n "${vm_pid}" ] && ! kill -0 "${vm_pid}" 2>/dev/null; then',
                '  echo "remote VM process exited during launch: pid=${vm_pid}" >&2',
                '  tail -n 80 "${OSWORLD_INSTANCE_LOGFILE}" >&2 || true',
                "  exit 1",
                "fi",
                "{",
                '  echo "detached_pid=${vm_pid:-${launcher_pid}}"',
                '  echo "remote_run wrapper exiting at $(date -Is)"',
                '} >> "${OSWORLD_INSTANCE_LOGFILE}" 2>&1 || true',
            ]
        )
        script_path.write_text("\n".join(script_lines), encoding="utf-8")
        script_path.chmod(0o700)
        return script_path, log_path

    def _probe_remote_launch_completed(
        self,
        log_path: Path,
        pidfile: Optional[str],
    ) -> Optional[str]:
        """Verify the remote launch wrapper completed despite a local SSH timeout.

        Returns the VM PID as a string if the wrapper logged its exit AND the
        VM process is still alive on the remote host; ``None`` otherwise.
        """
        if not pidfile:
            return None
        probe_cmd = (
            f"pid=$(cat {shlex.quote(pidfile)} 2>/dev/null); "
            f'if [ -z "${{pid}}" ]; then echo "NO_PIDFILE"; exit 10; fi; '
            f'if ! kill -0 "${{pid}}" 2>/dev/null; then '
            f'  echo "PID_DEAD pid=${{pid}}"; exit 11; '
            f"fi; "
            f'if ! grep -q "remote_run wrapper exiting" '
            f"  {shlex.quote(str(log_path))} 2>/dev/null; then "
            f'  echo "WRAPPER_INCOMPLETE pid=${{pid}}"; exit 12; '
            f"fi; "
            f'echo "OK pid=${{pid}}"'
        )
        try:
            proc = subprocess.run(
                [
                    *self._ssh_base(),
                    "-o",
                    f"ConnectTimeout={REMOTE_SSH_CONNECT_TIMEOUT_SEC}",
                    self._remote_vm_host,
                    probe_cmd,
                ],
                capture_output=True,
                text=True,
                timeout=max(15.0, REMOTE_SSH_CONNECT_TIMEOUT_SEC + 10.0),
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "Remote launch verification probe timed out on %s",
                self._remote_vm_host,
            )
            return None
        except Exception as exc:
            logger.warning(
                "Remote launch verification probe failed on %s: %s",
                self._remote_vm_host,
                exc,
            )
            return None
        stdout = (proc.stdout or "").strip()
        if proc.returncode != 0 or not stdout.startswith("OK"):
            logger.info(
                "Remote launch verification probe rejected on %s (rc=%s, out=%s)",
                self._remote_vm_host,
                proc.returncode,
                stdout[:200],
            )
            return None
        try:
            return stdout.split("pid=", 1)[1].strip() or None
        except IndexError:
            return None

    def _launch_remote(
        self,
        cmd: list[str],
        env: dict[str, str],
    ) -> None:
        """Launch a detached Singularity container on the remote host via SSH."""
        os.environ["SINGULARITY_REMOTE_HOST"] = self._remote_vm_host
        script_path, log_path = self._write_remote_run_script(cmd, env)
        launch_cmd = [
            *self._ssh_base(),
            "-o",
            f"ConnectTimeout={REMOTE_SSH_CONNECT_TIMEOUT_SEC}",
            self._remote_vm_host,
            "bash",
            str(script_path),
        ]
        logger.info(
            "Starting detached Singularity container on remote host=%s "
            "(script=%s, log=%s): %s",
            self._remote_vm_host,
            script_path,
            log_path,
            " ".join(launch_cmd),
        )
        launch_attempt = 0
        while True:
            launch_attempt += 1
            _wait_for_remote_ssh_ready(self._remote_vm_host, "remote VM launch")
            candidate = subprocess.Popen(
                launch_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            communicate_timeout = max(10.0, REMOTE_LAUNCH_GRACE_SEC + 5.0)
            try:
                stdout_bytes, stderr_bytes = candidate.communicate(
                    timeout=communicate_timeout
                )
                rc = candidate.returncode
            except subprocess.TimeoutExpired:
                candidate.kill()
                stdout_bytes, stderr_bytes = candidate.communicate()
                stdout = stdout_bytes.decode("utf-8", errors="replace")
                stderr = stderr_bytes.decode("utf-8", errors="replace")
                # Under load the SSH client can fail to deliver EOF promptly
                # even though the remote wrapper detached cleanly. The VM is
                # spawned via setsid + redirected fds, so killing the local SSH
                # client does not affect the VM. Verify remote state before
                # declaring failure.
                probed_pid = self._probe_remote_launch_completed(
                    log_path, env.get("OSWORLD_INSTANCE_PIDFILE")
                )
                if probed_pid:
                    logger.warning(
                        "Remote launch SSH did not return within %.1fs on %s "
                        "but wrapper completed (vm_pid=%s, log=%s); "
                        "treating as success.",
                        communicate_timeout,
                        self._remote_vm_host,
                        probed_pid,
                        log_path,
                    )
                    self._process = None
                    break
                raise RuntimeError(
                    "Remote launch wrapper did not detach promptly "
                    f"(host={self._remote_vm_host}, log={log_path}). "
                    f"Stdout: {stdout.strip()[:400]} "
                    f"Stderr: {stderr.strip()[:800]}"
                )

            stdout = stdout_bytes.decode("utf-8", errors="replace")
            stderr = stderr_bytes.decode("utf-8", errors="replace")
            if rc == 0:
                # The VM process is intentionally detached from the SSH process.
                # Cleanup uses OSWORLD_INSTANCE_PIDFILE on the remote host.
                self._process = None
                if launch_attempt > 1:
                    logger.info(
                        "Remote Singularity launch succeeded on %s after %d attempts.",
                        self._remote_vm_host,
                        launch_attempt,
                    )
                logger.info(
                    "Detached remote Singularity launch accepted on %s "
                    "(pidfile=%s, log=%s).",
                    self._remote_vm_host,
                    env.get("OSWORLD_INSTANCE_PIDFILE"),
                    log_path,
                )
                break

            if rc == 255:
                detail = (stderr or "ssh exited with code 255").strip()
                logger.warning(
                    "Remote launch SSH exited immediately on %s (attempt %d): %s. "
                    "Waiting for SSH and retrying.",
                    self._remote_vm_host,
                    launch_attempt,
                    detail[:500],
                )
                time.sleep(REMOTE_SSH_RETRY_DELAY_SEC)
                continue

            raise RuntimeError(
                "Remote launch failed before readiness check "
                f"(host={self._remote_vm_host}, exit_code={rc}). "
                f"Log: {log_path}. "
                f"Stdout: {(stdout or '').strip()[:400]} "
                f"Stderr: {(stderr or '').strip()[:800]}"
            )
