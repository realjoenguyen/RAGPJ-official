"""
Best-effort cleanup helpers for leaked Singularity per-instance directories.
"""

import logging
import os
import shutil
import re
import signal
import socket
import time
from pathlib import Path
from typing import Optional

from desktop_env.providers.singularity.constants import qmp_vmstate_root


logger = logging.getLogger("desktopenv.providers.singularity.SingularityProvider")

# Overlay bases we've already swept this process (keyed by resolved path string).
_orphan_swept_bases: set[str] = set()

# Don't remove dirs younger than this to avoid racing a brand-new instance
# whose owning process hasn't fully started yet.
_ORPHAN_GRACE_SEC = int(os.environ.get("SINGULARITY_ORPHAN_GRACE_SEC", "300"))
_QMP_VMSTATE_SHM_TRUE = {"1", "y", "yes", "true", "on"}


def _qmp_vmstate_sweep_root() -> Optional[Path]:
    """Return the root containing per-instance QMP vmstate dirs, if enabled."""
    enabled = os.environ.get("OSWORLD_QMP_VMSTATE_SHM", "").strip().lower()
    if enabled not in _QMP_VMSTATE_SHM_TRUE:
        return None
    configured = os.environ.get("OSWORLD_QMP_VMSTATE_DIR", "").strip()
    if not configured:
        return Path(qmp_vmstate_root())
    configured_path = Path(configured)
    if configured_path.name.startswith("instance-"):
        return configured_path.parent
    return configured_path


def _pid_is_alive(pid: int) -> bool:
    """Return True if *pid* is a running process (or we cannot tell)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but owned by another user
    except OSError:
        return True  # be conservative on unexpected errors


def _process_references(proc_dir: Path) -> list[bytes]:
    """Return cmdline and open-file targets for one process."""
    references = [(proc_dir / "cmdline").read_bytes()]
    comm = (proc_dir / "comm").read_text(encoding="utf-8", errors="replace").strip()
    if not (
        comm == "qemu"
        or comm.startswith("qemu-system")
        or comm.startswith("apptainer")
        or comm.startswith("singularity")
    ):
        return references
    try:
        fd_entries = list((proc_dir / "fd").iterdir())
    except FileNotFoundError:
        raise
    for fd_entry in fd_entries:
        try:
            references.append(os.fsencode(os.readlink(fd_entry)))
        except FileNotFoundError:
            continue  # descriptor closed during the scan
    return references


def _current_user_process_cmdlines() -> Optional[tuple[bytes, ...]]:
    """Return current-user process path references, or None when unsafe to scan.

    Instance directory PIDs belong to the launcher host.  For remotely launched
    VMs that PID is not meaningful on the target host, so a target-side QEMU or
    Singularity process referencing the directory is a second liveness signal.
    QEMU may use container-relative command-line paths, so open file descriptors
    must be inspected as well as ``cmdline`` before deleting a host directory.
    """
    proc_root = Path("/proc")
    try:
        proc_entries = list(proc_root.iterdir())
    except OSError:
        return None

    uid = os.getuid()
    references: list[bytes] = []
    for proc_dir in proc_entries:
        if not proc_dir.name.isdigit():
            continue
        try:
            if proc_dir.stat().st_uid != uid:
                continue
            references.extend(_process_references(proc_dir))
        except FileNotFoundError:
            continue  # process exited during the scan
        except (PermissionError, OSError):
            # If a same-user process cannot be inspected, preserve candidates.
            return None
    return tuple(references)


def _path_is_referenced(path: Path, cmdlines: Optional[tuple[bytes, ...]]) -> bool:
    """Return True when a live process references *path* or scanning was unsafe."""
    if cmdlines is None:
        return True
    needle = os.fsencode(str(path))
    return any(needle in cmdline for cmdline in cmdlines)


def _sweep_orphaned_instance_dirs(*roots: Path) -> int:
    """Remove old instance dirs whose owner is dead and path is unreferenced.

    Skips dirs younger than ``_ORPHAN_GRACE_SEC`` to avoid racing with newly
    created instances.  Returns the count of removed directories.
    """
    now = time.time()
    process_cmdlines = _current_user_process_cmdlines()
    removed = 0
    for root in roots:
        if not root.is_dir():
            continue
        try:
            entries = list(root.iterdir())
        except OSError as exc:
            logger.warning("Orphan sweep: cannot list %s: %s", root, exc)
            continue
        for entry in entries:
            if not entry.is_dir() or not entry.name.startswith("instance-"):
                continue
            parts = entry.name.split("-")
            # Expected format: instance-{timestamp}-{pid}
            if len(parts) != 3:
                continue
            try:
                ts = int(parts[1])
                pid = int(parts[2])
            except ValueError:
                continue
            age = now - ts
            if age < _ORPHAN_GRACE_SEC:
                continue
            if _pid_is_alive(pid):
                continue
            if _path_is_referenced(entry, process_cmdlines):
                logger.info(
                    "Orphan sweep: preserving %s because a live process references it",
                    entry,
                )
                continue
            try:
                shutil.rmtree(entry)
                removed += 1
                logger.info(
                    "Orphan sweep: removed %s (dead PID %d, age %.0fs)",
                    entry,
                    pid,
                    age,
                )
            except FileNotFoundError:
                # Another worker raced us to this orphan; nothing to do.
                continue
            except Exception as exc:
                logger.warning("Orphan sweep: failed to remove %s: %s", entry, exc)
    return removed



# Set in every VM's environment by our launchers (launch.py _build_launch_env,
# gt_rollout/parallel/execution.py candidates) to the launching host's name.
MANAGED_VM_ENV = "OSWORLD_MANAGED_VM"


def _proc_stat(pid: int) -> tuple[str, int, int]:
    """Return (comm, ppid, start time) of *pid* from /proc/<pid>/stat."""
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    comm = raw[raw.index("(") + 1 : raw.rindex(")")]
    fields = raw[raw.rindex(")") + 2 :].split()
    return comm, int(fields[1]), int(fields[19])


def _find_orphaned_local_vms() -> list[tuple[int, int, list[Path]]]:
    """Return (pid, start time, instance dirs) of this host's orphaned VMs.

    A live VM always has its Python worker among its ancestors. When a batch
    is killed, its QEMU processes outlive it under init and keep holding the
    host VM cap and memory. Only QEMUs whose MANAGED_VM_ENV names this host
    count: VMs started by hand carry no marker, and VMs another host launched
    here over ssh (main VMs or GT candidates) carry that host's name.
    The instance dirs are the ones the VM's own processes name (its overlay
    and storage dirs, and its QMP vmstate dir).
    """
    uid = os.getuid()
    marker = f"{MANAGED_VM_ENV}={socket.gethostname()}".encode()
    orphans = []
    for proc_dir in Path("/proc").iterdir():
        if not proc_dir.name.isdigit():
            continue
        pid = int(proc_dir.name)
        try:
            if proc_dir.stat().st_uid != uid:
                continue
            comm, ppid, start = _proc_stat(pid)
            if not (comm == "qemu" or comm.startswith("qemu-system")):
                continue
            environ = (proc_dir / "environ").read_bytes().split(b"\0")
            if marker not in environ:
                continue
            names = set(_INSTANCE_RE.findall((proc_dir / "cmdline").read_bytes()))
            owned = False
            while ppid > 1:
                names.update(_INSTANCE_RE.findall(Path(f"/proc/{ppid}/cmdline").read_bytes()))
                parent_comm, ppid, _ = _proc_stat(ppid)
                if parent_comm.startswith("python"):
                    owned = True
                    break
        except (FileNotFoundError, ProcessLookupError, ValueError):
            continue  # process exited during the scan
        except PermissionError:
            continue  # e.g. a setuid container starter's environ; not ours to kill
        if owned:
            continue
        dirs = []
        for name in names:
            name = name.decode()
            dirs += [Path(base) / sub / name for base in _OVERLAY_BASES for sub in ("storage", "overlays")]
            dirs.append(Path(qmp_vmstate_root()) / name)
        # launch.py exports the VM's own vmstate dir; only per-instance dirs are
        # removed, never a configured root.
        vmstate = next((e.split(b"=", 1)[1] for e in environ if e.startswith(b"OSWORLD_QMP_VMSTATE_DIR=")), b"")
        if Path(os.fsdecode(vmstate)).name.startswith("instance-"):
            dirs.append(Path(os.fsdecode(vmstate)))
        orphans.append((pid, start, dirs))
    return orphans


_INSTANCE_RE = re.compile(rb"instance-[0-9]+-[0-9]+")
# run_gta.sh puts overlays in /dev/shm; the provider default is /tmp.
_OVERLAY_BASES = ("/dev/shm/osworld-singularity", "/tmp/osworld-singularity")


def _same_process(pid: int, start: int) -> bool:
    """True if *pid* still runs and is the process we scanned (no PID reuse)."""
    try:
        return _proc_stat(pid)[2] == start
    except (FileNotFoundError, ProcessLookupError, ValueError):
        return False


def _signal_same_process(pid: int, start: int, sig: int) -> None:
    """Send *sig* to *pid* only if it is still the process we scanned."""
    try:
        if hasattr(os, "pidfd_open"):
            # A pidfd pins the process, so the start-time check cannot race PID reuse.
            fd = os.pidfd_open(pid)
            try:
                if _same_process(pid, start):
                    signal.pidfd_send_signal(fd, sig)
            finally:
                os.close(fd)
        elif _same_process(pid, start):
            # ponytail: microsecond reuse window without pidfd (conda Pythons built
            # on old glibc lack it); a PID wrap inside it is not realistic.
            os.kill(pid, sig)
    except ProcessLookupError:
        pass


def kill_orphaned_local_vms(timeout_s: float = 15.0) -> tuple[int, int]:
    """Kill orphaned local VMs and remove their instance dirs.

    Their container exits with QEMU. Returns (VMs killed, dirs removed).
    """
    orphans = _find_orphaned_local_vms()
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid, start, _ in orphans:
            _signal_same_process(pid, start, sig)
        deadline = time.time() + timeout_s
        while time.time() < deadline and any(_same_process(p, s) for p, s, _ in orphans):
            time.sleep(0.5)
    removed = 0
    for pid, start, dirs in orphans:
        if _same_process(pid, start):
            continue  # survived SIGKILL; keep its dirs
        for d in dirs:
            if d.is_dir():
                shutil.rmtree(d, ignore_errors=True)
                removed += not d.exists()
    return len(orphans), removed


if __name__ == "__main__":
    # Stale-VM check before a batch launches VMs on this host
    # (a batch launcher).
    import sys

    if "--dry-run" in sys.argv:
        found = _find_orphaned_local_vms()
        print(f"orphaned VMs: {len(found)} {[pid for pid, _, _ in found]}")
        sys.exit(0)
    killed, removed = kill_orphaned_local_vms()
    print(f"stale VM check: killed {killed} orphaned VM(s), removed {removed} instance dir(s)")
