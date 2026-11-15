"""Host command and HMP helpers for the warm VM pool."""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
import telnetlib
from typing import List

from .host import _with_parent_death_guard
from .warm_clock import time


logger = logging.getLogger("desktopenv.agent")
_HMP_PROMPT = b"(qemu) "


def _validated_hmp_response(response: bytes, *, command: str) -> str:
    """Decode one complete HMP response or fail closed on timeout/error."""
    if _HMP_PROMPT not in response:
        raise RuntimeError(
            f"HMP {command!r} response ended without a QEMU prompt "
            f"({len(response)} bytes)"
        )
    decoded = response.decode("utf-8", errors="replace")
    lines = decoded.replace("\r", "").splitlines()
    error_line = next(
        (line.strip() for line in lines if line.strip().startswith("Error:")),
        None,
    )
    if error_line is not None:
        raise RuntimeError(f"HMP {command!r} failed: {error_line}")
    return decoded


def _init_ssh_control_master(self) -> None:
    """Open a persistent SSH master connection for multiplexing."""
    try:
        subprocess.Popen(
            [
                "ssh",
                "-o",
                "ControlMaster=yes",
                "-o",
                f"ControlPath={self._ssh_control_path}",
                "-o",
                "ControlPersist=600",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=no",
                "-N",
                self.ssh_host,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.8)  # let master initialize
        logger.info("Warm pool: SSH ControlMaster opened to %s", self.ssh_host)
    except Exception as e:
        logger.warning("Warm pool: ControlMaster init failed: %s", e)
        self._ssh_control_path = None


def _ssh_args(self) -> List[str]:
    """Return ssh args using ControlMaster if available."""
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    if self._ssh_control_path:
        args += ["-o", f"ControlPath={self._ssh_control_path}"]
    return args


def _stop_ssh_control_master(self) -> None:
    if not self._ssh_control_path:
        return
    try:
        subprocess.run(
            [
                "ssh",
                "-O",
                "exit",
                "-o",
                f"ControlPath={self._ssh_control_path}",
                self.ssh_host,
            ],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        pass
    self._ssh_control_path = None


def _run_on_host(self, cmd: str, timeout: int = 30) -> str:
    """Run a shell command on the VM host (via SSH if remote)."""
    if self.ssh_host:
        full_cmd = self._ssh_args() + [
            self.ssh_host,
            "bash",
            "-c",
            shlex.quote(cmd),
        ]
    else:
        full_cmd = ["bash", "-c", cmd]
    r = subprocess.run(
        _with_parent_death_guard(full_cmd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"Host command failed (rc={r.returncode}): {cmd}\nstderr: {r.stderr[:500]}"
        )
    return r.stdout


def _run_on_host_nofail(self, cmd: str, timeout: int = 15) -> str:
    try:
        return self._run_on_host(cmd, timeout)
    except Exception:
        return ""


def _qemu_img_cmd(self, args: str, paths: List[str]) -> str:
    sif_path = getattr(self, "sif_path", "")
    if not sif_path:
        return f"qemu-img {args}"

    bind_dirs = []
    seen = set()
    for path in paths:
        if not path:
            continue
        directory = path if os.path.isdir(path) else os.path.dirname(path)
        if not directory or directory == "/" or directory in seen:
            continue
        seen.add(directory)
        bind_dirs.append(directory)
    bind_args = "".join(f" --bind {shlex.quote(path)}" for path in bind_dirs)
    fallback = f"apptainer exec{bind_args} {shlex.quote(sif_path)} qemu-img {args}"
    return (
        "if command -v qemu-img >/dev/null 2>&1; then "
        f"qemu-img {args}; else {fallback}; fi"
    )


def _get_hmp_session(self, monitor_port: int) -> telnetlib.Telnet:
    """Get or create a persistent telnet session to a VM's monitor port."""
    with self._hmp_lock:
        tn = self._hmp_sessions.get(monitor_port)
        if tn is not None:
            try:
                tn.sock.send(b"")  # liveness check
                return tn
            except Exception:
                self._hmp_sessions.pop(monitor_port, None)

        if self.ssh_host:
            import socket as _socket

            s = _socket.socket()
            s.bind(("", 0))
            local_port = s.getsockname()[1]
            s.close()
            fwd_args = self._ssh_args() + [
                "-O",
                "forward",
                "-L",
                f"{local_port}:localhost:{monitor_port}",
                self.ssh_host,
            ]
            try:
                subprocess.run(fwd_args, capture_output=True, timeout=5, check=True)
            except Exception:
                subprocess.Popen(
                    [
                        "ssh",
                        "-o",
                        "BatchMode=yes",
                        "-o",
                        "StrictHostKeyChecking=no",
                        "-N",
                        "-L",
                        f"{local_port}:localhost:{monitor_port}",
                        self.ssh_host,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                time.sleep(0.5)
            tn = telnetlib.Telnet("localhost", local_port, timeout=10)
        else:
            tn = telnetlib.Telnet("localhost", monitor_port, timeout=10)

        banner = tn.read_until(_HMP_PROMPT, timeout=5)
        try:
            _validated_hmp_response(banner, command="connect")
        except Exception:
            tn.close()
            raise
        self._hmp_sessions[monitor_port] = tn
        return tn


def _hmp_commands(
    self,
    monitor_port: int,
    cmds: List[str],
    timeout: float = 30.0,
) -> List[str]:
    """Send HMP commands using a persistent telnet session."""
    tn = self._get_hmp_session(monitor_port)
    results = []
    try:
        for cmd in cmds:
            tn.get_socket().sendall((cmd + "\n").encode("utf-8"))
            resp = tn.read_until(_HMP_PROMPT, timeout=timeout)
            results.append(_validated_hmp_response(resp, command=cmd))
        return results
    except Exception:
        with self._hmp_lock:
            self._hmp_sessions.pop(monitor_port, None)
        try:
            tn.close()
        except Exception:
            pass
        raise
