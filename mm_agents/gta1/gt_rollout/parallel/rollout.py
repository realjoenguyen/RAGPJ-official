"""
Parallel GT-Rollout manager.

This module intentionally keeps the public ``ParallelRolloutManager`` import path
stable while the implementation lives in focused sibling modules:

  - ``host`` for host commands, qemu-img, retained backing files, and port lookup
  - ``qemu_cmd`` for QEMU command-line extraction and rewrite rules
  - ``overlays`` for cold rollout overlay creation and page-cache prewarm
  - ``execution`` for VM launch and per-candidate action execution
  - ``cold`` for cold rollout orchestration
  - ``lifecycle`` for warm-pool cleanup and chaining lifecycle
"""

from __future__ import annotations

import os
import threading
from typing import TYPE_CHECKING, List, Optional, Tuple

if TYPE_CHECKING:
    from .warm_vm_pool import WarmVMPool

from .cold import rollout as rollout_impl
from .execution import (
    _execute_action_via_qga as _execute_action_via_qga_impl,
    _execute_on_rollout_vm as _execute_on_rollout_vm_impl,
    execute_live_action as execute_live_action_impl,
    _launch_vm as _launch_vm_impl,
    execute_live_actions as execute_live_actions_impl,
    prepare_live_state0 as prepare_live_state0_impl,
)
from .host import (
    _apptainer_exec_cmd as _apptainer_exec_cmd_impl,
    _cleanup_retained_backing_sources as _cleanup_retained_backing_sources_impl,
    _copy_qcow2_overlay as _copy_qcow2_overlay_impl,
    _create_backed_qcow2_overlay as _create_backed_qcow2_overlay_impl,
    _find_free_ports as _find_free_ports_impl,
    _is_tmpfs_path as _is_tmpfs_path_impl,
    _next_retained_backing_path as _next_retained_backing_path_impl,
    _qcow2_virtual_size as _qcow2_virtual_size_impl,
    _retained_backing_dir as _retained_backing_dir_impl,
    _run_on_host as _run_on_host_impl,
    _run_on_host_nofail as _run_on_host_nofail_impl,
    _wait_for_rollout_vm_ports as _wait_for_rollout_vm_ports_impl,
)
from .lifecycle import (
    _chain_from_best_sync as _chain_from_best_sync_impl,
    _cleanup_overlays as _cleanup_overlays_impl,
    _kill_rollout_vms as _kill_rollout_vms_impl,
    finalize_after_parallel_horizon as finalize_after_parallel_horizon_impl,
    prepare_for_task_reuse as prepare_for_task_reuse_impl,
    _register_warm_pool as _register_warm_pool_impl,
    _rollout_warm as _rollout_warm_impl,
    _wait_for_chain as _wait_for_chain_impl,
    chain_from_best as chain_from_best_impl,
    cleanup_all as cleanup_all_impl,
    cleanup_step as cleanup_step_impl,
    discard_warm_reload_prefetch as discard_warm_reload_prefetch_impl,
    invalidate_warm_pool as invalidate_warm_pool_impl,
    has_chained_source as has_chained_source_impl,
    is_chain_pending as is_chain_pending_impl,
    start_warm_reload_prefetch as start_warm_reload_prefetch_impl,
    wait_warm_reload_prefetch_main_release as wait_warm_reload_prefetch_main_release_impl,
)
from .overlays import (
    _create_overlays as _create_overlays_impl,
    _prewarm_page_cache as _prewarm_page_cache_impl,
    supports_chaining as supports_chaining_impl,
)
from .overlay_registry import OverlayRegistry
from .qemu_cmd import (
    _build_rollout_cmd as _build_rollout_cmd_impl,
    _cold_overlay_dir as _cold_overlay_dir_impl,
    _collect_bind_paths as _collect_bind_paths_impl,
    _container_to_host as _container_to_host_impl,
    _env_flag as _env_flag_impl,
    _extract_qemu_cmdline as _extract_qemu_cmdline_impl,
    _get_main_disk_host_path as _get_main_disk_host_path_impl,
    _has_qga_chardev as _has_qga_chardev_impl,
    _identify_disk_files as _identify_disk_files_impl,
    _is_qga_chardev as _is_qga_chardev_impl,
    _is_qga_device as _is_qga_device_impl,
    _parallel_qga_requested as _parallel_qga_requested_impl,
    _parallel_qga_strict as _parallel_qga_strict_impl,
    _rollout_artifact_token as _rollout_artifact_token_impl,
    _rewrite_qga_chardev_port as _rewrite_qga_chardev_port_impl,
)
from .vmstate import (
    _candidate_vmstate_copy_dir as _candidate_vmstate_copy_dir_impl,
    _cleanup_candidate_vmstate_copies as _cleanup_candidate_vmstate_copies_impl,
    _configured_vmstate_device as _configured_vmstate_device_impl,
    _configured_vmstate_path as _configured_vmstate_path_impl,
    _detach_vmstate_blockdev as _detach_vmstate_blockdev_impl,
    _ensure_vmstate_blockdev as _ensure_vmstate_blockdev_impl,
    _extract_vmstate_path_from_args as _extract_vmstate_path_from_args_impl,
    _external_vmstate_device as _external_vmstate_device_impl,
    _load_snapshot_on_rollout_vm as _load_snapshot_on_rollout_vm_impl,
    _prepare_candidate_vmstate_copies as _prepare_candidate_vmstate_copies_impl,
    _serialize_vmstate_loads as _serialize_vmstate_loads_impl,
    _validate_candidate_vmstate_paths as _validate_candidate_vmstate_paths_impl,
    _vmstate_load_stagger_s as _vmstate_load_stagger_s_impl,
)


class ParallelRolloutManager:
    """Manages k ephemeral QEMU instances for parallel GT-rollout.

    Supports two modes:
    - Cold mode (default): launch + kill K VMs each step
    - Warm pool mode: keep K VMs alive, swap disks + loadvm each step
    """

    def __init__(
        self,
        main_monitor_port: int,
        ssh_host: Optional[str],
        storage_base: str,
        instance_base: str,
        sif_path: str,
        snapshot_name: str = "gt_rollout_state",
        vm_image_path: str = "",
        overlay_dir: str = "",
    ):
        """
        Args:
            main_monitor_port: QEMU monitor telnet port of the main VM.
            ssh_host: Remote host where the VM runs (e.g. "vmhost1"), or
                      None for local.
            storage_base: Host path to VM's storage dir (bind-mounted as
                          /storage).  E.g. /tmp/osworld-singularity-.../storage
            instance_base: Host path to the instance base dir (parent of
                           storage/ and overlay/).  E.g. /tmp/osworld-singularity-...
            sif_path: Path to the Singularity/Apptainer SIF image (for
                      running qemu-img and qemu-system-x86_64).
            snapshot_name: Name of the savevm snapshot to restore.
            vm_image_path: Host path to the VM image file (e.g. Ubuntu_with_tinyproxy.qcow2).
                           Bound into containers as /System.qcow2 so qemu-img can resolve
                           boot.qcow2's backing chain.
            overlay_dir: Host path to the Singularity overlay dir containing
                         upper/boot.qcow2.  For remote mode this is
                         {instance_base}/overlay; for local mode it's a
                         separate directory under overlays_root.
        """
        self.main_monitor_port = main_monitor_port
        self.ssh_host = ssh_host
        self.storage_base = storage_base
        self.instance_base = instance_base
        self.sif_path = sif_path
        self.snapshot_name = snapshot_name
        self.vm_image_path = vm_image_path
        self.overlay_dir = overlay_dir or os.path.join(instance_base, "overlay")
        self.prewarm_page_cache = False  # Option 2: disabled by default
        self.balloon_target_mb: int = 0  # Balloon: inflate before savevm (0=disabled)

        # Cached QEMU cmdline (extracted once from the running main VM)
        self._base_qemu_args: Optional[List[str]] = None
        # Container-internal paths for the disk files
        self._disk_arg: Optional[str] = None  # e.g. "-hda" or "-drive"
        self._disk_path: Optional[str] = None  # e.g. "/boot.qcow2"
        self._pflash_paths: List[str] = []  # e.g. ["/storage/uefi.rom.qcow2"]

        # Track rollout resources for cleanup
        self._rollout_pids: List[str] = []
        self._overlay_dir: Optional[str] = None
        self._overlay_registry = OverlayRegistry()
        self._retained_backing_sources: List[str] = []
        self._retained_backing_counter: int = 0

        # Option 1: chain from VM_best - store per-step state
        self._port_pairs: List[Tuple[int, int]] = []  # (server, monitor) per VM
        self._qga_ports: List[int] = []
        self._qmp_ports: List[int] = []
        self._overlay_disks: List[str] = []  # qcow2 paths per VM
        self._chained_source: Optional[str] = None  # qcow2 to use instead of main VM
        self._chain_thread: Optional[threading.Thread] = None
        self._chain_error: Optional[Exception] = None

        # Warm VM pool (keeps K VMs alive across steps)
        self._warm_pool: Optional["WarmVMPool"] = None
        self.warm_pool_enabled: bool = False
        # Cross-task reuse is deliberately separate from warm-pool enablement.
        # Task-boundary cleanup must remain destructive unless both gates are on.
        self.warm_pool_reuse_tasks: bool = False
        self._warm_pool_invalidated: bool = False
        self._warm_reload_prefetch = None
        self._warm_reload_prefetch_state_lock = threading.Lock()

    @staticmethod
    def _reuse_path(value: Optional[str]) -> str:
        return os.path.normpath(str(value or ""))

    def warm_pool_identity(self) -> Tuple[object, ...]:
        """Return immutable ownership/config identity for task-boundary reuse."""
        return (
            self.ssh_host,
            self._reuse_path(self.storage_base),
            self._reuse_path(self.instance_base),
            self._reuse_path(self.vm_image_path),
            self._reuse_path(self.sif_path),
            self._reuse_path(self.overlay_dir),
            self.snapshot_name,
        )

    def rebind_for_task(
        self,
        *,
        main_monitor_port: int,
        ssh_host: Optional[str],
        storage_base: str,
        instance_base: str,
        sif_path: str,
        vm_image_path: str,
        overlay_dir: str,
        snapshot_name: str = "gt_rollout_state",
    ) -> bool:
        """Rebind same-owner manager to next task, or reject reuse safely."""
        candidate = (
            ssh_host,
            self._reuse_path(storage_base),
            self._reuse_path(instance_base),
            self._reuse_path(vm_image_path),
            self._reuse_path(sif_path),
            self._reuse_path(overlay_dir),
            snapshot_name,
        )
        if candidate != self.warm_pool_identity():
            return False
        if getattr(self, "_warm_pool_invalidated", False):
            return False
        if getattr(self, "_warm_reload_prefetch", None) is not None:
            return False
        chain_thread = getattr(self, "_chain_thread", None)
        if chain_thread is not None and chain_thread.is_alive():
            return False
        if getattr(self, "_chained_source", None) is not None:
            return False
        pool = getattr(self, "_warm_pool", None)
        if pool is None or not getattr(pool, "is_warm", False):
            return False
        if any(
            not hasattr(pool, attr)
            for attr in (
                "ssh_host",
                "storage_base",
                "vm_image_path",
                "sif_path",
                "snapshot_name",
            )
        ):
            return False
        pool_identity = (
            pool.ssh_host,
            self._reuse_path(pool.storage_base),
            self._reuse_path(pool.vm_image_path),
            self._reuse_path(pool.sif_path),
            pool.snapshot_name,
        )
        manager_identity = (
            self.ssh_host,
            self._reuse_path(self.storage_base),
            self._reuse_path(self.vm_image_path),
            self._reuse_path(self.sif_path),
            self.snapshot_name,
        )
        if pool_identity != manager_identity:
            return False
        self.main_monitor_port = int(main_monitor_port)
        self.warm_pool_reuse_tasks = True
        return True

    # Host helpers.
    _run_on_host = _run_on_host_impl
    _run_on_host_nofail = _run_on_host_nofail_impl
    _is_tmpfs_path = staticmethod(_is_tmpfs_path_impl)
    _copy_qcow2_overlay = _copy_qcow2_overlay_impl
    _qcow2_virtual_size = _qcow2_virtual_size_impl
    _create_backed_qcow2_overlay = _create_backed_qcow2_overlay_impl
    _retained_backing_dir = _retained_backing_dir_impl
    _next_retained_backing_path = _next_retained_backing_path_impl
    _cleanup_retained_backing_sources = _cleanup_retained_backing_sources_impl
    _apptainer_exec_cmd = _apptainer_exec_cmd_impl
    _find_free_ports = _find_free_ports_impl
    _wait_for_rollout_vm_ports = _wait_for_rollout_vm_ports_impl

    # QEMU command helpers.
    _extract_qemu_cmdline = _extract_qemu_cmdline_impl
    _identify_disk_files = _identify_disk_files_impl
    _container_to_host = _container_to_host_impl
    _get_main_disk_host_path = _get_main_disk_host_path_impl
    _rollout_artifact_token = _rollout_artifact_token_impl
    _cold_overlay_dir = _cold_overlay_dir_impl
    _env_flag = staticmethod(_env_flag_impl)
    _parallel_qga_requested = _parallel_qga_requested_impl
    _parallel_qga_strict = _parallel_qga_strict_impl
    _is_qga_chardev = staticmethod(_is_qga_chardev_impl)
    _is_qga_device = staticmethod(_is_qga_device_impl)
    _has_qga_chardev = classmethod(_has_qga_chardev_impl)
    _rewrite_qga_chardev_port = staticmethod(_rewrite_qga_chardev_port_impl)
    _build_rollout_cmd = _build_rollout_cmd_impl
    _collect_bind_paths = _collect_bind_paths_impl

    # External vmstate helpers.
    _configured_vmstate_device = _configured_vmstate_device_impl
    _external_vmstate_device = _external_vmstate_device_impl
    _serialize_vmstate_loads = _serialize_vmstate_loads_impl
    _vmstate_load_stagger_s = staticmethod(_vmstate_load_stagger_s_impl)
    _load_snapshot_on_rollout_vm = _load_snapshot_on_rollout_vm_impl
    _configured_vmstate_path = _configured_vmstate_path_impl
    _extract_vmstate_path_from_args = _extract_vmstate_path_from_args_impl
    _candidate_vmstate_copy_dir = _candidate_vmstate_copy_dir_impl
    _prepare_candidate_vmstate_copies = _prepare_candidate_vmstate_copies_impl
    _validate_candidate_vmstate_paths = _validate_candidate_vmstate_paths_impl
    _cleanup_candidate_vmstate_copies = _cleanup_candidate_vmstate_copies_impl
    _ensure_vmstate_blockdev = _ensure_vmstate_blockdev_impl
    _detach_vmstate_blockdev = _detach_vmstate_blockdev_impl

    # Overlay and execution helpers.
    _create_overlays = _create_overlays_impl
    supports_chaining = supports_chaining_impl
    _prewarm_page_cache = _prewarm_page_cache_impl
    _execute_action_via_qga = _execute_action_via_qga_impl
    _launch_vm = _launch_vm_impl
    _execute_on_rollout_vm = _execute_on_rollout_vm_impl
    prepare_live_state0 = prepare_live_state0_impl
    execute_live_action = execute_live_action_impl
    execute_live_actions = execute_live_actions_impl

    # Cold rollout orchestration.
    rollout = rollout_impl

    # Lifecycle helpers split from the previous monolithic manager class.
    _register_warm_pool = _register_warm_pool_impl
    finalize_after_parallel_horizon = finalize_after_parallel_horizon_impl
    start_warm_reload_prefetch = start_warm_reload_prefetch_impl
    wait_warm_reload_prefetch_main_release = wait_warm_reload_prefetch_main_release_impl
    discard_warm_reload_prefetch = discard_warm_reload_prefetch_impl
    _rollout_warm = _rollout_warm_impl
    _kill_rollout_vms = _kill_rollout_vms_impl
    _cleanup_overlays = _cleanup_overlays_impl
    cleanup_all = cleanup_all_impl
    invalidate_warm_pool = invalidate_warm_pool_impl
    prepare_for_task_reuse = prepare_for_task_reuse_impl
    chain_from_best = chain_from_best_impl
    _chain_from_best_sync = _chain_from_best_sync_impl
    _wait_for_chain = _wait_for_chain_impl
    is_chain_pending = is_chain_pending_impl
    has_chained_source = has_chained_source_impl
    cleanup_step = cleanup_step_impl
