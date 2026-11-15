"""Host-side command and image helpers for parallel GT-rollout."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import time
from typing import List, Optional

from filelock import FileLock
from scripts.python.qemu.common import host_port_launch_lock


logger = logging.getLogger("desktopenv.agent")
_PDEATHSIG_EXEC = Path(__file__).with_name("_pdeathsig_exec.py")


def _with_parent_death_guard(full_cmd: List[str]) -> List[str]:
    """Wrap a host command so long copies die if the worker process is killed."""
    if os.name != "posix" or not _PDEATHSIG_EXEC.exists():
        return full_cmd
    return [
        sys.executable,
        str(_PDEATHSIG_EXEC),
        str(os.getpid()),
        *full_cmd,
    ]


def rollout_port_launch_lock(ssh_host: Optional[str]) -> FileLock:
    """Return shared lock protecting free-port discovery through QEMU bind.

    ``bind(0)`` only proves a port is free while the socket stays open. Cold
    rollouts cannot pass those sockets into QEMU, so concurrent workers used to
    select the same ports after closing them. A lock keyed by VM host closes
    that allocation-to-bind race. The default lock directory lives in the
    user's shared cache so launchers on different submit hosts still coordinate
    when they target the same remote VM host.
    """
    return host_port_launch_lock(ssh_host)


def _run_on_host(self, cmd: str, timeout: int = 30) -> str:
    """Run a shell command on the VM host (via SSH if remote)."""
    if self.ssh_host:
        # Rotate across multiple mux sockets to avoid server MaxSessions
        # (default 10). With 4 sockets we get ~40 concurrent sessions.
        _mux_idx = os.getpid() % 4
        _ctl_path = os.path.expanduser(f"~/.ssh/cm-%r@%h:%p-mux{_mux_idx}")
        full_cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            f"ControlPath={_ctl_path}",
            "-o",
            "ControlMaster=auto",
            "-o",
            "ControlPersist=10m",
            self.ssh_host,
            "bash",
            "-c",
            shlex.quote(cmd),
        ]
    else:
        full_cmd = ["bash", "-c", cmd]
    guarded_cmd = _with_parent_death_guard(full_cmd)
    max_attempts = 4 if self.ssh_host else 1
    for attempt in range(1, max_attempts + 1):
        r = subprocess.run(
            guarded_cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if r.returncode == 0:
            return r.stdout
        # rc=255 is SSH transport error (mux saturated, connection refused)
        if r.returncode == 255 and attempt < max_attempts:
            logging.getLogger(__name__).warning(
                "SSH command failed (attempt %d/%d), retrying in %ds: %s",
                attempt,
                max_attempts,
                attempt,
                r.stderr[:200],
            )
            time.sleep(attempt)  # 1s, 2s, 3s backoff
            continue
        raise RuntimeError(
            f"Host command failed (rc={r.returncode}): {cmd}\nstderr: {r.stderr[:500]}"
        )
    raise RuntimeError(f"Host command failed without a result: {cmd}")


def _run_on_host_nofail(self, cmd: str, timeout: int = 15) -> str:
    """Like _run_on_host but returns empty string on failure."""
    try:
        return self._run_on_host(cmd, timeout)
    except Exception:
        return ""


def _is_tmpfs_path(path: str) -> bool:
    return (
        path == "/dev/shm"
        or path.startswith("/dev/shm/")
        or path == "/run/shm"
        or path.startswith("/run/shm/")
    )


def _procfs_main_disk_copy_source(self, src: str, exc: BaseException) -> str:
    """Return a live-QEMU procfs disk path when the host overlay path vanished."""
    message = str(exc).lower()
    if "cannot stat" not in message and "no such file" not in message:
        return ""

    disk_path = getattr(self, "_disk_path", None)
    if not disk_path or not str(disk_path).startswith("/"):
        return ""
    try:
        expected_src = self._container_to_host(str(disk_path))
    except Exception:
        return ""
    if os.path.normpath(src) != os.path.normpath(expected_src):
        return ""

    container_path = "/" + str(disk_path).lstrip("/")
    storage_dir = str(getattr(self, "storage_base", "") or "")
    monitor_port = getattr(self, "main_monitor_port", None)
    port_assignment = (
        f"port={int(monitor_port)}; " if monitor_port is not None else 'port=""; '
    )
    script = (
        f"disk={shlex.quote(container_path)}; "
        f"storage_dir={shlex.quote(storage_dir)}; "
        f"{port_assignment}"
        'for pid in $(pgrep -u "$(id -u)" -f qemu-system 2>/dev/null || true); do '
        'root=/proc/${pid}/root; candidate="${root}${disk}"; '
        '[ -e "$candidate" ] || continue; '
        'if [ -n "$storage_dir" ] && [ -d "$root/storage" ] '
        '&& [ -d "$storage_dir" ] '
        '&& [ "$root/storage" -ef "$storage_dir" ]; then '
        'printf %s "$candidate"; exit 0; '
        "fi; "
        "done; "
        'if [ -n "$port" ]; then '
        'pid=$(ss -H -tlnp 2>/dev/null | awk -v needle=":$port" '
        "'index($0, needle) { print; exit }' | "
        r"sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p'); "
        'if [ -z "$pid" ]; then '
        'for candidate_pid in $(pgrep -u "$(id -u)" -f qemu-system 2>/dev/null || true); do '
        'cmd=$(tr "\\0" " " < /proc/$candidate_pid/cmdline 2>/dev/null || true); '
        'case "$cmd" in *":$port"*|*"=$port"*) pid=$candidate_pid; break;; esac; '
        "done; "
        "fi; "
        "candidate=/proc/${pid}/root${disk}; "
        '[ -n "$pid" ] && [ -e "$candidate" ] && printf %s "$candidate"; '
        "fi"
    )
    return self._run_on_host_nofail(script, timeout=5).strip()


def _copy_sparse_qcow2_overlay(self, src: str, dst: str) -> None:
    sparse_cmd = f"cp --sparse=always {shlex.quote(src)} {shlex.quote(dst)}"
    self._run_on_host(sparse_cmd, timeout=300)


def _raise_missing_main_disk_source(
    self,
    src: str,
    dst: str,
    exc: BaseException,
) -> None:
    disk_path = getattr(self, "_disk_path", None) or "unknown"
    raise RuntimeError(
        "Parallel rollout: main VM disk source disappeared before overlay copy "
        f"({src} -> {dst}) and no live QEMU process exposes {disk_path}. "
        "The main VM likely exited or its remote instance directory was cleaned up; "
        "replace the VM and retry the task."
    ) from exc


def _copy_qcow2_overlay(self, src: str, dst: str) -> None:
    """Copy a qcow2 overlay, falling back when reflink is unsupported."""
    if self._is_tmpfs_path(src) or self._is_tmpfs_path(dst):
        try:
            _copy_sparse_qcow2_overlay(self, src, dst)
        except Exception as exc:
            fallback_src = _procfs_main_disk_copy_source(self, src, exc)
            if not fallback_src:
                _raise_missing_main_disk_source(self, src, dst, exc)
            logger.warning(
                "Parallel rollout: main disk source %s disappeared; "
                "copying via live QEMU mount namespace %s",
                src,
                fallback_src,
            )
            _copy_sparse_qcow2_overlay(self, fallback_src, dst)
        return

    reflink_cmd = f"cp --reflink=always {shlex.quote(src)} {shlex.quote(dst)}"
    try:
        self._run_on_host(reflink_cmd)
        return
    except Exception as exc:
        message = str(exc).lower()
        if not any(
            marker in message
            for marker in (
                "operation not supported",
                "not supported",
                "invalid cross-device link",
                "cross-device",
            )
        ):
            raise
        logger.warning(
            "Parallel rollout: reflink copy unsupported for %s -> %s; "
            "falling back to sparse copy",
            src,
            dst,
        )

    try:
        _copy_sparse_qcow2_overlay(self, src, dst)
    except Exception as exc:
        fallback_src = _procfs_main_disk_copy_source(self, src, exc)
        if not fallback_src:
            _raise_missing_main_disk_source(self, src, dst, exc)
        logger.warning(
            "Parallel rollout: main disk source %s disappeared; "
            "copying via live QEMU mount namespace %s",
            src,
            fallback_src,
        )
        _copy_sparse_qcow2_overlay(self, fallback_src, dst)


def _qcow2_virtual_size(self, src: str) -> int:
    """Return the virtual size of a qcow2 source image."""
    info = self._run_on_host(
        f"qemu-img info --output=json -U {shlex.quote(src)}",
        timeout=10,
    )
    try:
        size = int(json.loads(info).get("virtual-size", 0))
    except Exception as exc:
        raise RuntimeError(f"Could not parse qemu-img info for {src}: {info}") from exc
    if size <= 0:
        raise RuntimeError(f"qemu-img info for {src} did not include virtual-size")
    return size


def _create_backed_qcow2_overlay(
    self,
    src: str,
    dst: str,
    virtual_size: Optional[int] = None,
) -> None:
    """Create a tiny writable qcow2 delta backed by ``src``."""
    if virtual_size is None:
        virtual_size = self._qcow2_virtual_size(src)
    self._run_on_host(
        f"qemu-img create -f qcow2 -u -b {shlex.quote(src)} "
        f"-F qcow2 {shlex.quote(dst)} {int(virtual_size)}",
        timeout=10,
    )


def _retained_backing_dir(self) -> str:
    return os.path.join(
        self.storage_base,
        "gt_rollout_backings",
        f"pool_{self._rollout_artifact_token()}",
    )


def _next_retained_backing_path(self) -> str:
    self._retained_backing_counter += 1
    backing_dir = self._retained_backing_dir()
    self._run_on_host(f"mkdir -p {shlex.quote(backing_dir)}")
    return os.path.join(
        backing_dir,
        f"source_{self._retained_backing_counter}.qcow2",
    )


def _cleanup_retained_backing_sources(self) -> None:
    """Remove chained-source backing files once no overlay depends on them."""
    if self._retained_backing_sources:
        quoted = " ".join(shlex.quote(path) for path in self._retained_backing_sources)
        self._run_on_host_nofail(f"rm -f {quoted}", timeout=30)
        self._retained_backing_sources.clear()
    self._run_on_host_nofail(
        f"rmdir {shlex.quote(self._retained_backing_dir())} 2>/dev/null || true"
    )


def _apptainer_exec_cmd(self, inner_cmd: str, binds: List[str] = ()) -> str:
    """Build an apptainer exec command string for the host."""
    bind_args = ""
    for b in binds:
        bind_args += f" --bind {shlex.quote(b)}"
    return f"apptainer exec{bind_args} {shlex.quote(self.sif_path)} {inner_cmd}"


def _find_free_ports(self, count: int) -> List[int]:
    """Find `count` free TCP ports on the VM host."""
    if count <= 0:
        return []
    if not self.ssh_host:
        sockets = []
        try:
            for _ in range(count):
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind(("", 0))
                sockets.append(sock)
            return [int(sock.getsockname()[1]) for sock in sockets]
        finally:
            for sock in sockets:
                sock.close()

    # Use a single-line Python script with semicolons to avoid
    # shell escaping issues with newlines in the SSH command.
    script = (
        f"python3 -c "
        f"'import socket; s=[socket.socket() for _ in range({count})]; "
        f'[x.bind(("",0)) for x in s]; '
        f'print(" ".join(str(x.getsockname()[1]) for x in s)); '
        f"[x.close() for x in s]'"
    )
    output = self._run_on_host(script)
    return [int(p) for p in output.strip().split()]


def _wait_for_rollout_vm_ports(
    self,
    pid: str,
    ports: List[int],
    *,
    timeout_s: Optional[float] = None,
) -> None:
    """Wait until one launched candidate owns time to bind all its ports.

    Caller must keep :func:`rollout_port_launch_lock` held until this returns.
    Checking the launch PID as well as listeners prevents accepting another
    worker's QMP/HTTP service after candidate QEMU exits on a port collision.
    """
    clean_pid = str(pid or "").strip()
    if not clean_pid.isdigit():
        raise RuntimeError(f"Invalid rollout VM PID: {pid!r}")
    clean_ports = sorted({int(port) for port in ports if int(port) > 0})
    if not clean_ports:
        raise RuntimeError("Rollout VM launch has no ports to verify")
    if timeout_s is None:
        try:
            timeout_s = float(os.environ.get("GT_ROLLOUT_PORT_BIND_TIMEOUT", "10"))
        except (TypeError, ValueError):
            timeout_s = 10.0
    timeout_s = max(0.1, float(timeout_s))
    attempts = max(1, int(timeout_s * 10))
    port_words = " ".join(str(port) for port in clean_ports)
    script = (
        "set +e; "
        f"pid={shlex.quote(clean_pid)}; ports=( {port_words} ); "
        f"attempts={attempts}; "
        "for ((attempt=1; attempt<=attempts; attempt++)); do "
        "state=$(ps -o stat= -p \"$pid\" 2>/dev/null | awk '{print $1}'); "
        "case \"$state\" in ''|Z*) "
        'echo "rollout VM process $pid exited before binding ports: ${ports[*]}" '
        ">&2; exit 42;; esac; "
        "listeners=$(ss -H -ltn 2>/dev/null) || { "
        "echo 'ss failed while verifying rollout VM ports' >&2; exit 44; }; "
        "missing=''; "
        'for port in "${ports[@]}"; do '
        'case "$listeners" in *":$port "*) ;; *) missing="$missing $port";; esac; '
        "done; "
        '[ -z "$missing" ] && exit 0; '
        "sleep 0.1; "
        "done; "
        'echo "rollout VM process $pid did not bind ports:$missing" >&2; exit 43'
    )
    self._run_on_host(script, timeout=max(5, int(timeout_s) + 5))
