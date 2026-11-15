"""Shared helpers for QEMU snapshot managers."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
from pathlib import Path
import socket
import subprocess
import time
import uuid
from typing import Optional, Tuple

from filelock import FileLock

logger = logging.getLogger("desktopenv.agent")
_PORT_LAUNCH_LOCK_TIMEOUT_S = 120.0


class QEMUMonitorError(Exception):
    """Error communicating with a QEMU monitor."""


class QEMUIdentityError(QEMUMonitorError):
    """The connected monitor belongs to a different QEMU than expected."""


def host_port_launch_lock(host: Optional[str] = None) -> FileLock:
    """Serialize free-port discovery through listener startup on one host.

    A socket bound to port zero only reserves its selected port until that
    socket closes. Callers that cannot pass the reservation socket to their
    child process must hold this shared lock until the real listener is ready.
    """
    host_key = str(host or socket.gethostname()).strip().lower() or "local"
    digest = hashlib.sha256(host_key.encode("utf-8")).hexdigest()[:20]
    configured_dir = os.environ.get("GT_ROLLOUT_PORT_LOCK_DIR", "").strip()
    lock_dir = (
        Path(configured_dir).expanduser()
        if configured_dir
        else (Path.home() / ".cache" / "osworld" / "gt_rollout_port_locks")
    )
    lock_dir.mkdir(parents=True, exist_ok=True)
    try:
        timeout = float(
            os.environ.get(
                "GT_ROLLOUT_PORT_LOCK_TIMEOUT",
                str(_PORT_LAUNCH_LOCK_TIMEOUT_S),
            )
        )
    except (TypeError, ValueError):
        timeout = _PORT_LAUNCH_LOCK_TIMEOUT_S
    return FileLock(str(lock_dir / f"{digest}.lock"), timeout=max(1.0, timeout))


def _ssh_control_path() -> str:
    """Per-worker ControlMaster socket path for ssh tunnel multiplexing.

    Keyed by PID so each worker owns its own multiplex master. Previously
    workers shared one master per (remote_host, port, user) triple; when any
    one worker's ssh client exited (keepalive timeout under load, close()
    terminating the master, ExitOnForwardFailure), every sibling's forward
    died simultaneously with `returncode=0, stderr=<empty>`. That signature
    was observed across all 20 vmhost1 workers in run_20260414@233245
    (70 "SSH tunnel died" events).

    Openssh refuses sockets longer than ~108 bytes, so keep the path short.
    """
    uid = os.getuid() if hasattr(os, "getuid") else 0
    pid = os.getpid()
    d = f"/tmp/osworld-ssh-cm-{uid}"
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
    except Exception:
        pass
    return f"{d}/cm-{pid}-%h-%p-%r"


def _find_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _unique_ssh_tunnel_control_path() -> str:
    """Return a short ControlPath owned by exactly one forwarding process."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    directory = f"/tmp/osworld-ssh-fwd-{uid}"
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
    except Exception:
        pass
    return f"{directory}/fwd-{os.getpid()}-{uuid.uuid4().hex[:16]}"


class SSHLocalForward:
    """Small owner for an SSH local port forward to a QEMU monitor."""

    def __init__(self, ssh_host: str, remote_port: int, *, label: str = "SSH tunnel"):
        self.ssh_host = ssh_host
        self.remote_port = remote_port
        self.label = label
        self.local_port: Optional[int] = None
        self.proc: Optional[subprocess.Popen] = None
        self.control_path: Optional[str] = None

    def open(self) -> Tuple[str, int]:
        """Open the tunnel and return the localhost endpoint to connect to."""
        # Coordinate with local cold-rollout QEMU launches. Without this lock,
        # an SSH tunnel can claim a port after rollout discovery releases its
        # temporary bind but before QEMU binds the real monitor listener.
        with host_port_launch_lock():
            self.local_port = _find_free_local_port()
            self.control_path = _unique_ssh_tunnel_control_path()
            ssh_cmd = [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ServerAliveCountMax=3",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "TCPKeepAlive=yes",
                "-o",
                "ControlMaster=yes",
                "-o",
                f"ControlPath={self.control_path}",
                "-o",
                "ControlPersist=no",
                "-N",
                "-L",
                f"{self.local_port}:localhost:{self.remote_port}",
                self.ssh_host,
            ]
            print(
                f"  Opening SSH tunnel: localhost:{self.local_port} -> "
                f"{self.ssh_host}:localhost:{self.remote_port}"
                + (" (QMP)" if self.label.startswith("QMP") else "")
            )
            self.proc = subprocess.Popen(
                ssh_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
            self._wait_ready()
        return "localhost", self.local_port

    def _read_stderr(self) -> str:
        if not self.proc or not self.proc.stderr:
            return ""
        try:
            return self.proc.stderr.read().decode().strip()
        except Exception:
            return ""

    def _wait_ready(
        self,
        *,
        timeout_s: float = 6.0,
        poll_interval_s: float = 0.05,
    ) -> None:
        if self.local_port is None:
            raise QEMUMonitorError(f"{self.label} has no local port assigned")

        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self.proc is None:
                raise QEMUMonitorError(
                    f"{self.label} has no forwarding process to own local port "
                    f"{self.local_port}"
                )
            exit_code = self.proc.poll()
            if exit_code is not None:
                raise QEMUMonitorError(
                    f"{self.label} exited before local forward became ready: "
                    + self.failure_detail(exit_code=exit_code)
                )
            try:
                with socket.create_connection(
                    ("127.0.0.1", self.local_port), timeout=0.25
                ):
                    exit_code = self.proc.poll()
                    if exit_code is not None:
                        raise QEMUMonitorError(
                            f"{self.label} exited while probing local forward: "
                            + self.failure_detail(exit_code=exit_code)
                        )
                    return
            except OSError:
                pass

            time.sleep(poll_interval_s)

        if self.proc and self.proc.poll() is not None:
            raise QEMUMonitorError(
                f"{self.label} exited before local forward became ready: "
                + self.failure_detail(exit_code=self.proc.returncode)
            )
        raise QEMUMonitorError(
            f"Timed out waiting for {self.label} local port "
            f"{self.local_port} to become ready for {self.ssh_host}"
        )

    def has_exited(self) -> bool:
        return bool(self.proc and self.proc.poll() is not None)

    def failure_detail(
        self,
        *,
        exit_code: Optional[int] = None,
        stderr: Optional[str] = None,
    ) -> str:
        if exit_code is None and self.proc:
            exit_code = self.proc.returncode
        if stderr is None:
            stderr = self._read_stderr()
        detail = f"returncode={exit_code}"
        detail += f", stderr={stderr}" if stderr else ", stderr=<empty>"
        return detail

    def close(self) -> None:
        if self.proc:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None
        if self.control_path:
            try:
                os.unlink(self.control_path)
            except FileNotFoundError:
                pass
            except Exception:
                logger.debug(
                    "Failed removing SSH tunnel ControlPath %s",
                    self.control_path,
                    exc_info=True,
                )
            self.control_path = None


def _snapshot_host_key(ssh_host: Optional[str]) -> str:
    return ssh_host or "local"


def _acquire_snapshot_slot(ssh_host: Optional[str]):
    """Acquire a snapshot slot for this host (savevm/loadvm/delvm share).

    Returns a context manager; falls back to a no-op on any import/setup
    error so monitor ops never hang forever waiting for a broken gate.
    """
    try:
        from desktop_env.snapshot_gate import snapshot_gate_limit, snapshot_slot
    except Exception:
        return contextlib.nullcontext()
    # Keep the VM fleet large, but avoid letting every worker hit QEMU's
    # monitor/snapshot path at the same time. Set this env var to 0 to disable.
    max_conc, _ = snapshot_gate_limit()
    if max_conc == 0:
        return contextlib.nullcontext()
    return snapshot_slot(
        _snapshot_host_key(ssh_host),
        kind="snapshot",
        max_concurrent=max_conc,
    )
