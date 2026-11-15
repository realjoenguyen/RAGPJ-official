"""
Local and remote process cleanup for Singularity provider instances.
"""

import logging
import os
import signal
import shutil
import subprocess
import threading
import time
from pathlib import Path

import psutil

from desktop_env.providers.singularity.constants import WAIT_TIME
from desktop_env.providers.singularity.remote import (
    _is_port_free_on_remote,
    _kill_remote_singularity_instance,
)
from desktop_env.qemu_crash_logging import append_qemu_kill_audit, write_qemu_process_status


logger = logging.getLogger("desktopenv.providers.singularity.SingularityProvider")


class CleanupMixin:
    """Stop VM processes and remove per-instance storage."""

    def _audit_signal(self, pid, sig, *, role: str = "main", caller: str = "cleanup") -> None:
        """Record signal intent; never let diagnostics change teardown."""
        def write_audit() -> None:
            try:
                append_qemu_kill_audit(
                    caller=caller,
                    role=role,
                    pid=pid,
                    signal=getattr(sig, "name", sig),
                    host=getattr(self, "_remote_vm_host", None) or None,
                    qmp=getattr(self, "qmp_port", None),
                    artifact=getattr(self, "_remote_instance_base", None)
                    or getattr(self, "_overlay_dir", None)
                    or getattr(self, "_instance_dir", None),
                )
            except Exception:
                pass

        try:
            audit_thread = threading.Thread(target=write_audit, daemon=True)
            audit_thread.start()
            audit_thread.join(timeout=0.05)
        except Exception:
            pass

    def _instance_listener_ports(self) -> set[int]:
        ports: set[int] = set(self._allocated_ports or set())
        for port in (
            self.server_port,
            self.vnc_port,
            self.chromium_port,
            self.vlc_port,
            getattr(self, "monitor_port", None),
        ):
            if isinstance(port, int):
                ports.add(port)
        return ports

    def _listener_pids_for_ports(self, target_ports: set[int]) -> set[int]:
        listener_pids: set[int] = set()
        for conn in psutil.net_connections(kind="inet"):
            if conn.status != psutil.CONN_LISTEN:
                continue
            if not conn.laddr or not conn.pid:
                continue
            if conn.laddr.port not in target_ports:
                continue
            # Match this VM's QEMU and its nginx VNC proxy. Both are VM-owned
            # and bound to this VM's own (never-reused) ports, so killing them
            # here is safe. nginx in particular is a separate daemon that does
            # NOT exit when QEMU dies and is in its own session (so the
            # teardown session sweep misses it) — without this it orphans on
            # every VM recycle. VM hostfwd ports overlap with common services
            # (e.g. VLC base port 8080 = monitor's default FLASK_PORT), but
            # those are python (the monitor's Flask), not qemu/nginx, so they
            # never match and are left untouched.
            pid = int(conn.pid)
            try:
                _pname = psutil.Process(pid).name()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if not (_pname.startswith("qemu") or _pname.startswith("nginx")):
                continue
            listener_pids.add(pid)
        return listener_pids

    def _signal_process_groups(self, process_groups: set[int], sig: int) -> None:
        for pgid in sorted(process_groups):
            if pgid <= 0:
                continue
            try:
                self._audit_signal(pgid, sig, role="listener_group", caller="_signal_process_groups")
                os.killpg(pgid, sig)
            except Exception:
                continue

    def _terminate_local_listener_processes(self, listener_pids: set[int]) -> None:
        processes_to_wait: list[psutil.Process] = []
        process_groups_to_kill: set[int] = set()
        for pid in sorted(listener_pids):
            try:
                proc = psutil.Process(pid)
            except Exception:
                continue
            try:
                process_groups_to_kill.add(os.getpgid(pid))
            except Exception:
                pass
            for candidate in proc.children(recursive=True) + [proc]:
                try:
                    candidate_pid = getattr(candidate, "pid", "unknown")
                except Exception:
                    candidate_pid = "unknown"
                try:
                    self._audit_signal(
                        candidate_pid,
                        signal.SIGTERM,
                        role="listener",
                        caller="_terminate_local_listener_processes",
                    )
                except Exception:
                    pass
                try:
                    candidate.terminate()
                    processes_to_wait.append(candidate)
                except Exception:
                    continue

        self._signal_process_groups(process_groups_to_kill, signal.SIGTERM)
        alive = (
            psutil.wait_procs(processes_to_wait, timeout=2)[1]
            if processes_to_wait
            else []
        )
        for proc in alive:
            try:
                proc_pid = getattr(proc, "pid", "unknown")
            except Exception:
                proc_pid = "unknown"
            try:
                self._audit_signal(
                    proc_pid,
                    signal.SIGKILL,
                    role="listener",
                    caller="_terminate_local_listener_processes",
                )
            except Exception:
                pass
            try:
                proc.kill()
            except Exception:
                continue
        self._signal_process_groups(process_groups_to_kill, signal.SIGKILL)

    def _kill_lingering_local_vm_processes(self) -> None:
        """Best-effort kill of local listener processes for this VM instance."""
        ports = self._instance_listener_ports()
        if not ports:
            return

        cleanup_logged = False
        deadline = time.time() + 12
        while True:
            try:
                listener_pids = self._listener_pids_for_ports(ports)
            except Exception as e:
                logger.warning("Failed to inspect local listener processes: %s", e)
                return

            if not listener_pids:
                if cleanup_logged:
                    logger.info(
                        "Cleaned up lingering local VM listener process(es) for ports %s",
                        sorted(ports),
                    )
                return

            if not cleanup_logged:
                logger.info(
                    "Cleaning up lingering local VM listener process(es) for ports %s: pids=%s",
                    sorted(ports),
                    sorted(listener_pids),
                )
                cleanup_logged = True

            self._terminate_local_listener_processes(listener_pids)
            if time.time() < deadline:
                time.sleep(0.5)
                continue

            try:
                remaining_listener_pids = self._listener_pids_for_ports(ports)
            except Exception as e:
                logger.warning(
                    "Failed to verify lingering local VM listener cleanup for ports %s: %s",
                    sorted(ports),
                    e,
                )
                return
            logger.warning(
                "Lingering local VM listener process(es) remain after cleanup for ports %s: pids=%s",
                sorted(ports),
                sorted(remaining_listener_pids),
            )
            return

    def _wait_for_remote_port_release(self, remote_base: str, server_port: int) -> None:
        max_wait, interval = 20, 2
        for attempt in range(max_wait // interval):
            if _is_port_free_on_remote(self._remote_vm_host, server_port):
                return
            if attempt == 2:
                logger.warning(
                    "Server port %s still in use on %s; retrying kill before rm",
                    server_port,
                    self._remote_vm_host,
                )
                _kill_remote_singularity_instance(
                    self._remote_vm_host, remote_base, server_port
                )
                time.sleep(5)
            else:
                time.sleep(interval)

        if not _is_port_free_on_remote(self._remote_vm_host, server_port):
            logger.warning(
                "Server port %s still in use on %s after %ss (ports are never reused)",
                server_port,
                self._remote_vm_host,
                max_wait,
            )

    def _remove_remote_instance_dir(self, remote_base: str) -> None:
        try:
            r = self._ssh_run(
                [
                    *self._ssh_base(),
                    self._remote_vm_host,
                    "rm",
                    "-rf",
                    remote_base,
                ],
                timeout=30,
                context="remove remote instance dir",
            )
            if r.returncode == 0:
                logger.info(
                    "Removed remote instance dir on %s: %s",
                    self._remote_vm_host,
                    remote_base,
                )
            else:
                logger.warning(
                    "Failed to remove remote instance dir: %s", r.stderr or r.stdout
                )
        except Exception as e:
            logger.warning("Failed to remove remote instance dir: %s", e)

    def _stop_remote_instance(self) -> None:
        remote_base = getattr(self, "_remote_instance_base", None)
        server_port = getattr(self, "server_port", None)
        if not remote_base or not self._remote_vm_host:
            return
        _kill_remote_singularity_instance(
            self._remote_vm_host, remote_base, server_port
        )
        time.sleep(WAIT_TIME)
        if server_port is not None:
            self._wait_for_remote_port_release(remote_base, server_port)
        self._remove_remote_instance_dir(remote_base)
        self._remote_instance_base = None

    def _signal_vm_process(self, sig: int) -> None:
        if self._process is None:
            return
        if self._remote_vm_host:
            self._audit_signal(
                getattr(self._process, "pid", "remote"),
                sig,
                role="main",
                caller="_signal_vm_process",
            )
            if sig == signal.SIGTERM:
                self._process.terminate()
            else:
                self._process.kill()
            return
        try:
            self._audit_signal(
                self._process.pid,
                sig,
                role="main",
                caller="_signal_vm_process",
            )
            os.killpg(self._process.pid, sig)
        except Exception:
            if sig == signal.SIGTERM:
                self._audit_signal(
                    self._process.pid,
                    sig,
                    role="main",
                    caller="_signal_vm_process_fallback",
                )
                self._process.terminate()
            else:
                self._audit_signal(
                    self._process.pid,
                    sig,
                    role="main",
                    caller="_signal_vm_process_fallback",
                )
                self._process.kill()
        self._kill_local_vm_session(sig)

    def _kill_local_vm_session(self, sig: int) -> None:
        """Sweep the VM launcher's setsid session to reap detached helpers.

        The launcher is a session leader (Popen ``start_new_session=True``), so
        its descendants — qemu plus the apptainer FUSE helpers (squashfuse,
        fuse-overlayfs) — share its session id even after they reparent to init
        and leave the launcher's process group. ``os.killpg`` above only reaches
        the launcher's group, and the FUSE helpers bind no ports so the
        listener-based cleanup never sees them; without this they orphan on
        every VM teardown and become unattributable once qemu exits.
        """
        pid = getattr(self._process, "pid", None)
        if not pid:
            return
        try:
            # Never signal our own session (the launcher is a fresh session, so
            # this should never match — but guard against catastrophe).
            if os.getsid(0) == pid:
                return
        except Exception:
            pass
        try:
            self._audit_signal(
                pid,
                sig,
                role="session",
                caller="_kill_local_vm_session",
            )
            subprocess.run(
                ["pkill", f"-{int(sig)}", "-s", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except Exception:
            pass

    def _stop_container_process(self) -> None:
        if self._process is None:
            return
        logger.info("Stopping Singularity container...")
        process = self._process
        try:
            self._signal_vm_process(signal.SIGTERM)
            try:
                self._process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self._signal_vm_process(signal.SIGKILL)
                self._process.wait()
        except Exception as e:
            logger.error("Error stopping container: %s", e)
        finally:
            try:
                write_qemu_process_status(
                    getattr(self, "_qemu_status_path", None),
                    role="main",
                    pid=getattr(process, "pid", ""),
                    returncode=getattr(process, "returncode", None),
                    host=getattr(self, "_remote_vm_host", None) or None,
                    qmp=getattr(self, "qmp_port", None),
                    artifact=getattr(self, "_remote_instance_base", None)
                    or getattr(self, "_overlay_dir", None)
                    or getattr(self, "_instance_dir", None),
                    stderr_path=getattr(self, "_qemu_stderr_path", None),
                )
            except Exception:
                pass
            stderr_file = getattr(self, "_qemu_stderr_file", None)
            if stderr_file is not None:
                try:
                    stderr_file.close()
                except Exception:
                    pass
                self._qemu_stderr_file = None
            self._process = None
            time.sleep(WAIT_TIME)

    def _remove_instance_path(self, path_value, label: str) -> None:
        if not path_value:
            return
        path = Path(path_value)
        if not path.is_dir():
            return
        try:
            shutil.rmtree(path, ignore_errors=True)
            logger.info("Removed instance %s: %s", label, path)
        except Exception as e:
            logger.warning("Failed to remove instance %s: %s", label, e)

    def _cleanup_qmp_vmstate_dir(self) -> None:
        vmstate_dir = getattr(self, "_qmp_vmstate_dir", None)
        if not vmstate_dir:
            return
        if self._remote_vm_host:
            try:
                r = self._ssh_run(
                    [
                        *self._ssh_base(),
                        self._remote_vm_host,
                        "rm",
                        "-rf",
                        vmstate_dir,
                    ],
                    timeout=30,
                    context="remove qmp vmstate dir",
                )
                if r.returncode != 0:
                    logger.warning(
                        "Failed to remove remote qmp vmstate dir: %s",
                        r.stderr or r.stdout,
                    )
            except Exception as e:
                logger.warning("Failed to remove remote qmp vmstate dir: %s", e)
        else:
            self._remove_instance_path(vmstate_dir, "qmp vmstate")
        self._qmp_vmstate_dir = None

    def _cleanup_instance_dirs(self) -> None:
        self._cleanup_qmp_vmstate_dir()
        self._remove_instance_path(getattr(self, "_storage_dir", None), "storage")
        self._storage_dir = None
        self._remove_instance_path(getattr(self, "_overlay_dir", None), "overlay")
        self._overlay_dir = None
        self._remove_instance_path(getattr(self, "_instance_dir", None), "override dir")
        self._instance_dir = None

    def stop_emulator(self, path_to_vm: str, region=None, *args, **kwargs):
        """Terminate the Singularity container and remove instance dirs. Call when done or on failure."""
        self._stop_remote_instance()
        self._stop_container_process()
        if not self._remote_vm_host:
            self._kill_lingering_local_vm_processes()
        self._cleanup_instance_dirs()
        self._release_ports()
