"""
Dynamic host-port allocation for Singularity-backed OSWorld VMs.
"""

import json
import logging
import os
import re
import socket
import time
from typing import Optional

import psutil
from filelock import FileLock

try:
    from filelock import Timeout as FileLockTimeout
except ImportError:
    from filelock._error import Timeout as FileLockTimeout

from desktop_env.providers.singularity.constants import (
    DEFAULT_APP_PORT,
    DEFAULT_CHROMIUM_PORT,
    DEFAULT_MONITOR_PORT,
    DEFAULT_QGA_PORT,
    DEFAULT_QMP_PORT,
    DEFAULT_RDP_PORT,
    DEFAULT_SERVER_PORT,
    DEFAULT_SSH_PORT,
    DEFAULT_VLC_PORT,
    DEFAULT_VNC_PORT,
    DEFAULT_WEBSOCKET_PORT,
    LOCK_ACQUIRE_RETRIES,
    LOCK_RETRY_DELAY_SEC,
    LOCK_TIMEOUT,
)


logger = logging.getLogger("desktopenv.providers.singularity.SingularityProvider")


class PortAllocationError(Exception):
    pass


class PortAllocationMixin:
    """Reserve per-VM host ports under a shared file lock."""

    def _get_used_ports(self) -> set[int]:
        """Get all currently used TCP ports on this host (LISTEN only)."""
        ports: set[int] = set()
        try:
            for conn in psutil.net_connections(kind="inet"):
                if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port:
                    ports.add(conn.laddr.port)
        except Exception as e:
            logger.warning("Failed to enumerate used ports via psutil: %s", e)
        return ports

    def _get_remote_used_ports(self) -> set[int]:
        """Get all listening TCP ports on the remote host via a single SSH call.

        Results are cached for 30s so allocating 8 ports in quick succession
        (under the lock) only triggers one SSH round-trip.
        """
        now = time.time()
        cache = getattr(self, "_remote_used_ports_cache", None)
        if cache is not None:
            cached_ports, cached_time = cache
            if now - cached_time < 30:
                return cached_ports

        if not self._remote_vm_host:
            return set()

        ports: set[int] = set()
        try:
            r = self._ssh_run(
                [
                    *self._ssh_base(),
                    self._remote_vm_host,
                    "ss -tln 2>/dev/null || netstat -tln 2>/dev/null",
                ],
                timeout=15,
                context="remote port scan",
            )
            if r.returncode != 0:
                logger.warning(
                    "Failed to enumerate remote ports on %s (rc=%s); "
                    "falling back to reserved-only allocation",
                    self._remote_vm_host,
                    r.returncode,
                )
                return ports
            for line in (r.stdout or "").splitlines():
                # Match :PORT in local-address column (peer port is always * for LISTEN)
                for m in re.finditer(r":(\d+)(?:\s|$)", line):
                    try:
                        ports.add(int(m.group(1)))
                    except ValueError:
                        continue
            logger.debug(
                "Remote port scan on %s found %d listening ports",
                self._remote_vm_host,
                len(ports),
            )
        except Exception as e:
            logger.warning(
                "Failed to enumerate remote ports on %s: %s; "
                "falling back to reserved-only allocation",
                self._remote_vm_host,
                e,
            )
        self._remote_used_ports_cache = (ports, now)
        return ports

    def _load_reserved_ports(self) -> set[int]:
        """Load ports reserved for currently running VMs (from state file)."""
        reserved: set[int] = set()
        if self.ports_state_file.exists():
            try:
                data = json.loads(self.ports_state_file.read_text())
                if isinstance(data, list):
                    for p in data:
                        try:
                            reserved.add(int(p))
                        except Exception:
                            continue
            except Exception as e:
                logger.warning(
                    "Failed to read Singularity ports state file %s: %s",
                    self.ports_state_file,
                    e,
                )

        # NOTE: Do NOT prune reserved ports based on current net connections.
        # At allocation time, the VM may not have bound its ports yet, so
        # relying on psutil.net_connections() can cause us to "forget" ports
        # that are about to be used and accidentally reassign them to new VMs.
        # We rely on explicit cleanup (terminate_all_instances.sh) to clear
        # this file when VMs are torn down.
        return reserved

    def _save_reserved_ports(self, reserved: set[int]) -> None:
        """Persist reserved ports to state file."""
        try:
            self.ports_state_file.write_text(json.dumps(sorted(reserved)))
        except Exception as e:
            logger.warning(
                "Failed to write Singularity ports state file %s: %s",
                self.ports_state_file,
                e,
            )

    def _release_ports(self) -> None:
        """Release this instance's ports from the shared state file.

        Without this, restarts accumulate reserved ports until the entire
        port range is exhausted.
        """
        if not self._allocated_ports:
            return
        lock = FileLock(str(self.lock_file), timeout=LOCK_TIMEOUT)
        try:
            with lock:
                reserved = self._load_reserved_ports()
                reserved -= self._allocated_ports
                self._save_reserved_ports(reserved)
                logger.debug(
                    "Released %d ports; %d still reserved",
                    len(self._allocated_ports),
                    len(reserved),
                )
        except Exception as e:
            logger.warning("Failed to release ports: %s", e)
        self._allocated_ports = set()

    def _allocate_port(self, start_port: int, reserved_ports: set[int]) -> int:
        """Find the next available TCP port, checking both reserved and actually-in-use ports."""
        used_ports = getattr(self, "_used_ports_snapshot", None)
        if used_ports is None:
            used_ports = self._scan_used_ports()
        used_ports = used_ports | reserved_ports
        port = start_port
        while port < 65535:
            if port not in used_ports:
                reserved_ports.add(port)
                return port
            port += 1
        raise PortAllocationError(
            f"No available ports found starting from {start_port}"
        )

    def _enforce_vm_limit(self, reserved_ports: set[int]) -> None:
        raw_max_vms = os.environ.get("SINGULARITY_MAX_VMS")
        if raw_max_vms is None or not raw_max_vms.strip():
            return
        max_vms = int(raw_max_vms)
        if max_vms <= 0:
            return
        current_vms = len(reserved_ports) // max(1, self._ports_per_vm())
        if current_vms >= max_vms:
            raise RuntimeError(
                f"VM limit reached on {socket.gethostname()}: {current_vms} VMs already running "
                f"(max {max_vms}). Unset SINGULARITY_MAX_VMS or set it to 0 to disable."
            )

    @staticmethod
    def _qga_port_enabled() -> bool:
        """QEMU Guest Agent port is only used by GT-rollout (config.sh adds the
        QGA virtio-serial device only when OSWORLD_ENABLE_QGA is set, which the
        launcher passes truthy for gt_rollout only). Skip reserving it for
        normal VM runs so they don't consume a host-port slot for an unused
        device."""
        from desktop_env.qga_policy import qga_env_flag

        return qga_env_flag("OSWORLD_ENABLE_QGA", False)

    @staticmethod
    def _app_port_enabled() -> bool:
        """Guest app REST port (guest 8000) is only used by ScienceBoard apps;
        ScienceBoardDesktopEnv sets OSWORLD_ENABLE_APP_PORT=1 before launch."""
        return os.environ.get("OSWORLD_ENABLE_APP_PORT", "0").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
            "y",
        }

    def _ports_per_vm(self) -> int:
        """Host ports reserved per VM, used to estimate live VM count.

        Nine ports are always reserved; QGA (gt_rollout) and the app REST port
        (ScienceBoard) are optional, matching ``_next_instance_ports``.
        """
        return (
            9
            + (1 if self._qga_port_enabled() else 0)
            + (1 if self._app_port_enabled() else 0)
        )

    def _scan_used_ports(self) -> set[int]:
        if getattr(self, "_use_local_ports", True):
            return self._get_used_ports()
        return self._get_remote_used_ports()

    def _next_instance_ports(self, reserved_ports: set[int]) -> dict[str, int]:
        # Scan host sockets once per VM, not once per port: on a busy host
        # psutil.net_connections takes ~0.7s, and this runs under the shared
        # port lock, so 9 scans made 100 parallel launches time out on it.
        # Ports taken earlier in this call are in reserved_ports.
        self._used_ports_snapshot = self._scan_used_ports()
        try:
            ports = {
                "vnc": self._allocate_port(DEFAULT_VNC_PORT, reserved_ports),
                "server": self._allocate_port(DEFAULT_SERVER_PORT, reserved_ports),
                "chromium": self._allocate_port(DEFAULT_CHROMIUM_PORT, reserved_ports),
                "vlc": self._allocate_port(DEFAULT_VLC_PORT, reserved_ports),
                "monitor": self._allocate_port(DEFAULT_MONITOR_PORT, reserved_ports),
                "qmp": self._allocate_port(DEFAULT_QMP_PORT, reserved_ports),
                "websocket": self._allocate_port(DEFAULT_WEBSOCKET_PORT, reserved_ports),
                "ssh": self._allocate_port(DEFAULT_SSH_PORT, reserved_ports),
                "rdp": self._allocate_port(DEFAULT_RDP_PORT, reserved_ports),
            }
            if self._qga_port_enabled():
                ports["qga"] = self._allocate_port(DEFAULT_QGA_PORT, reserved_ports)
            if self._app_port_enabled():
                ports["app"] = self._allocate_port(DEFAULT_APP_PORT, reserved_ports)
        finally:
            self._used_ports_snapshot = None
        return ports

    def _apply_launch_ports(self, launch_ports: dict[str, int]) -> None:
        self.vnc_port = launch_ports["vnc"]
        self.server_port = launch_ports["server"]
        self.chromium_port = launch_ports["chromium"]
        self.vlc_port = launch_ports["vlc"]
        self.monitor_port = launch_ports["monitor"]
        self.qmp_port = launch_ports["qmp"]
        # Optional ports: qga (gt_rollout only), app (ScienceBoard only).
        self.qga_port = launch_ports.get("qga")
        self.ssh_port = launch_ports["ssh"]
        self.rdp_port = launch_ports["rdp"]
        self.websocket_port = launch_ports["websocket"]
        self.app_port = launch_ports.get("app")
        self._allocated_ports = set(launch_ports.values())

    def _log_allocated_ports(self, launch_ports: dict[str, int]) -> None:
        logger.info(
            "Using dynamic ports: Server=%s, VNC=%s, Chrome=%s, VLC=%s, "
            "SSH=%s, RDP=%s, Monitor=%s, QMP=%s, QGA=%s, App=%s, WebSocket=%s",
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

    def _reserve_instance_resources(
        self,
        storage_root,
        overlays_root,
        overrides_root,
        nginx_template,
    ) -> dict[str, int]:
        lock = FileLock(str(self.lock_file), timeout=LOCK_TIMEOUT)
        last_lock_error: Optional[Exception] = None
        for lock_attempt in range(1, LOCK_ACQUIRE_RETRIES + 1):
            try:
                with lock:
                    reserved_ports = self._load_reserved_ports()
                    self._enforce_vm_limit(reserved_ports)
                    launch_ports = self._next_instance_ports(reserved_ports)
                    self._prepare_instance_layout(
                        storage_root,
                        overlays_root,
                        overrides_root,
                        nginx_template,
                        launch_ports,
                    )
                    self._save_reserved_ports(reserved_ports)
                    self._apply_launch_ports(launch_ports)
                    self._log_allocated_ports(launch_ports)
                    return launch_ports
            except FileLockTimeout as e:
                last_lock_error = e
                if lock_attempt < LOCK_ACQUIRE_RETRIES:
                    logger.warning(
                        "Port lock not acquired (attempt %d/%d); retrying in %.1fs ...",
                        lock_attempt,
                        LOCK_ACQUIRE_RETRIES,
                        LOCK_RETRY_DELAY_SEC,
                    )
                    time.sleep(LOCK_RETRY_DELAY_SEC)
                    continue
                logger.error(
                    "Port lock could not be acquired after %d attempts",
                    LOCK_ACQUIRE_RETRIES,
                )
                raise
        raise last_lock_error or RuntimeError("Failed to reserve Singularity ports")
