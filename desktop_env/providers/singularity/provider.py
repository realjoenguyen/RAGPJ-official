"""
Singularity provider: runs the same OSWorld Docker image via Singularity
(docker://happysixd/osworld-docker). Use when Docker is not available (e.g. HPC).

Designed to support **multiple VMs per host** by dynamically allocating host
ports (similar to the Docker provider) and passing them into patched copies of
the image's internal scripts (nginx, network, config, display).
"""

import logging
import os
import platform
import subprocess
from pathlib import Path
from typing import Optional

from desktop_env.providers.base import DEFAULT_RAM_SIZE, Provider
from desktop_env.providers.singularity.cleanup import CleanupMixin
from desktop_env.providers.singularity.constants import (
    _normalize_remote_vm_host,
    _sanitize_host_key,
    _workspace_dir,
)
from desktop_env.providers.singularity.launch import LaunchMixin
from desktop_env.providers.singularity.ports import (
    PortAllocationError,
    PortAllocationMixin,
)
from desktop_env.providers.singularity.readiness import ReadinessMixin
from desktop_env.providers.singularity.remote import _has_kvm_on_remote
from desktop_env.providers.singularity.snapshots import SnapshotMixin
from desktop_env.providers.singularity.ssh import SSHMixin


logger = logging.getLogger("desktopenv.providers.singularity.SingularityProvider")
logger.setLevel(logging.INFO)


class SingularityProvider(
    SSHMixin,
    PortAllocationMixin,
    ReadinessMixin,
    CleanupMixin,
    LaunchMixin,
    SnapshotMixin,
    Provider,
):
    def __init__(self, region: str):
        super().__init__(region)

        # After _wait_for_vm_ready (/platform OK), server is up; short delay is enough.
        if "SETUP_CONNECT_INITIAL_DELAY" not in os.environ:
            os.environ["SETUP_CONNECT_INITIAL_DELAY"] = "2"
        # Post-setup settle delay is chosen per-task in
        # desktop_env.controllers.post_setup_delays (heavy tasks -> 60s, else 10s).
        # Set SETUP_POST_SETUP_DELAY explicitly in the environment to override.
        # Clipboard paste is more reliable than raw key typing for special characters
        # across VM keyboard layouts (e.g. "<br/>" in terminals/editors).
        if "OSWORLD_TYPE_USE_CLIPBOARD" not in os.environ:
            os.environ["OSWORLD_TYPE_USE_CLIPBOARD"] = "1"

        # Ports will be allocated dynamically when starting the VM
        self.server_port: Optional[int] = None
        self.vnc_port: Optional[int] = None
        self.chromium_port: Optional[int] = None
        self.vlc_port: Optional[int] = None
        self.monitor_port: Optional[int] = None
        self.qmp_port: Optional[int] = None
        self.qga_port: Optional[int] = None
        self.ssh_port: Optional[int] = None
        self.rdp_port: Optional[int] = None
        self.websocket_port: Optional[int] = None
        # Forwarded guest app REST port (guest 8000; ScienceBoard apps).
        self.app_port: Optional[int] = None

        self._process: Optional[subprocess.Popen] = None

        # Auto-shutdown timeout in seconds. Disabled by default (0).
        # Set VM_TIMEOUT_SECONDS env var to enable (e.g. 3600 = 60 minutes).
        # The timer runs on the VM host so it survives host-side Python crashes.
        try:
            self._vm_timeout = int(os.environ.get("VM_TIMEOUT_SECONDS", "0"))
        except (TypeError, ValueError):
            self._vm_timeout = 0

        self.environment = {
            "DISK_SIZE": "32G",
            "RAM_SIZE": os.environ.get("RAM_SIZE", DEFAULT_RAM_SIZE["singularity"]),
            "CPU_CORES": os.environ.get("CPU_CORES", "2"),
        }

        # When SINGULARITY_SSH_VM_HOST is set, launch containers on that host via SSH
        # (e.g. run Python workers on gpu-node10, VMs on vmhost1). Use NFS-backed
        # lock/state so all workers share port allocation; skip local port check.
        raw_ssh_host = os.environ.get("SINGULARITY_SSH_VM_HOST")
        self._remote_vm_host = _normalize_remote_vm_host(raw_ssh_host)
        if raw_ssh_host and not self._remote_vm_host:
            logger.info(
                "SINGULARITY_SSH_VM_HOST=%r matches local hostname; "
                "running VMs locally (no SSH overhead).",
                raw_ssh_host,
            )

        # KVM detection must match the actual VM execution host.
        if self._remote_vm_host:
            kvm_status = _has_kvm_on_remote(self._remote_vm_host)
            if kvm_status is True:
                logger.info(
                    "KVM detected on remote host %s; hardware acceleration enabled.",
                    self._remote_vm_host,
                )
            elif kvm_status is False:
                raise RuntimeError(
                    "KVM is required for Singularity VMs, but remote host "
                    f"{self._remote_vm_host} does not expose a writable /dev/kvm."
                )
            else:
                raise RuntimeError(
                    "KVM is required for Singularity VMs, but support on remote host "
                    f"{self._remote_vm_host} could not be verified."
                )
        else:
            if not (os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.W_OK)):
                raise RuntimeError(
                    "KVM is required for Singularity VMs, but local /dev/kvm is "
                    "missing or not writable."
                )

        if self._remote_vm_host:
            workspace_path = _workspace_dir()
            # Scope lock/state by actual remote VM host to avoid unnecessary contention
            # across independent hosts (e.g. vmhost1 and gpu-node11 running concurrently).
            remote_host_key = _sanitize_host_key(self._remote_vm_host)
            self.lock_file = (
                workspace_path
                / f".singularity_port_allocation_remote_{remote_host_key}.lck"
            )
            self.ports_state_file = (
                workspace_path
                / f".singularity_ports_state_remote_{remote_host_key}.json"
            )
            self._use_local_ports = False
            self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        else:
            self._use_local_ports = True
            temp_dir_env = os.getenv("TEMP") if platform.system() == "Windows" else None
            temp_dir = Path(temp_dir_env or "/tmp")
            # Per uid: /tmp is shared, and another user's 0644 lock blocks ours.
            # ponytail: users no longer serialize reservation, so two users can pick
            # the same free port before either binds; share a 0666 lock if that bites.
            uid = os.getuid()
            self.lock_file = temp_dir / f"singularity_port_allocation_{uid}.lck"
            self.ports_state_file = temp_dir / f"singularity_ports_state_{uid}.json"
            self.lock_file.parent.mkdir(parents=True, exist_ok=True)

        # Per-instance override directory (created lazily in start_emulator)
        self._instance_dir: Optional[Path] = None
        self._qmp_vmstate_dir: Optional[str] = None
        # Ports we allocated (for release on stop when using dynamic allocation)
        self._allocated_ports: set[int] = set()

    def get_ip_address(self, path_to_vm: str) -> str:
        if not all(
            [self.server_port, self.chromium_port, self.vnc_port, self.vlc_port]
        ):
            raise RuntimeError("VM not started - ports not set")
        host = self._host_for_requests()
        base = f"{host}:{self.server_port}:{self.chromium_port}:{self.vnc_port}:{self.vlc_port}"
        # Optional 6th field: forwarded guest app port (guest 8000). Parsers
        # that only know the 5-field format keep working.
        if self.app_port:
            return f"{base}:{self.app_port}"
        return base


__all__ = ["PortAllocationError", "SingularityProvider"]
