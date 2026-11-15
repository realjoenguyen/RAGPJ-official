"""
Warm VM Pool: keep K QEMU VMs alive across GT-Rollout steps.

Eliminates per-step VM boot (~28s) by reusing existing QEMU processes.
For each step:
  1. Pause main VM
  2. Create K tiny qcow2 delta overlays backed by the main qcow2 snapshot
  3. Resume main VM
  4. Per warm VM (parallel): stop → loadvm → cont
  5. Execute K actions, capture screenshots

Optimizations:
  - SSH ControlMaster: reuse TCP connections (skip ~1s handshake per call)
  - Persistent telnet sessions: keep HMP monitor connections alive
  - Balloon savevm: shrink RAM snapshot before save
  - Backing overlays: metadata-only qcow2 deltas, optionally on tmpfs

Falls back to cold launch on K mismatch or any reload failure.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import shlex
import subprocess
import telnetlib
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Tuple

import requests

from desktop_env.snapshot_gate import try_acquire_slot

from .warm_clock import time
from .candidate_execution import (
    execute_action_and_capture_post,
    execute_action_via_qga_for_owner,
)
from .warm_host import (
    _get_hmp_session as _get_hmp_session_impl,
    _hmp_commands as _hmp_commands_impl,
    _init_ssh_control_master as _init_ssh_control_master_impl,
    _qemu_img_cmd as _qemu_img_cmd_impl,
    _run_on_host as _run_on_host_impl,
    _run_on_host_nofail as _run_on_host_nofail_impl,
    _ssh_args as _ssh_args_impl,
    _stop_ssh_control_master as _stop_ssh_control_master_impl,
)
from .warm_probes import (
    _hmp_info_status as _hmp_info_status_impl,
    _http_screenshot_bytes as _http_screenshot_bytes_impl,
    _qmp_port_for_idx as _qmp_port_for_idx_impl,
    _qmp_screenshot_bytes as _qmp_screenshot_bytes_impl,
    _screenshot_hash as _screenshot_hash_impl,
    _strip_hmp_ansi as _strip_hmp_ansi_impl,
    _wait_for_guest_recovery as _wait_for_guest_recovery_impl,
    _warm_qemu_screenshot_enabled as _warm_qemu_screenshot_enabled_impl,
    _warm_screenshot_bytes as _warm_screenshot_bytes_impl,
    _warm_screenshot_hash as _warm_screenshot_hash_impl,
)
from .warm_reload import (
    _ensure_ficlone_helper as _ensure_ficlone_helper_impl,
    _pool_artifact_token as _pool_artifact_token_impl,
    _reload_parallel as _reload_parallel_impl,
    _warm_overlay_dir as _warm_overlay_dir_impl,
    resume_prefetched_candidates as resume_prefetched_candidates_impl,
    warm_reload as warm_reload_impl,
)
from .overlay_registry import OverlayRegistry
from .process_ownership import REAP_HOST_TIMEOUT_S, build_rollout_vm_reap_script
from .settle import (
    capture_stable_state0,
    refresh_prepared_state0,
    settle_rollout_vm,
)
from .shared import (
    add_parallel_timing,
    candidate_vmstate_copy_root,
    env_flag,
    make_candidate_timing,
    make_parallel_manager_timing,
    parallel_qga_requested,
    parallel_qga_strict,
    per_candidate_vmstate_copies_enabled,
    replay_state0_cursor,
)
from .vmstate import (
    cleanup_candidate_vmstate_copies,
    detach_owner_vmstate_blockdev,
    ensure_owner_vmstate_blockdev,
    prepare_candidate_vmstate_copies,
    validate_candidate_vmstate_paths,
)
from scripts.python.qemu import QGAGuestAgent, QMPQEMUSnapshotManager

logger = logging.getLogger("desktopenv.agent")
_VMSTATE_LOAD_LOCK = threading.Lock()

# Exposed for existing tests and ad-hoc monkeypatching of this legacy module.
_COMPAT_PATCH_TARGETS = (subprocess, requests)


class WarmVMPool:
    """Manages K persistent QEMU VMs for warm GT-rollout across steps."""

    def __init__(
        self,
        ssh_host: Optional[str],
        storage_base: str,
        snapshot_name: str = "gt_rollout_state",
        sif_path: str = "",
        vm_image_path: str = "",
    ):
        """
        Args:
            ssh_host: Remote VM host (e.g. "vmhost1"), or None for local.
            storage_base: Host path to storage dir for overlay files.
            snapshot_name: Name of the savevm snapshot to load.
            sif_path: Apptainer SIF image (for qemu-img convert).
            vm_image_path: VM image bound as /System.qcow2 (backing chain root).
        """
        self.ssh_host = ssh_host
        self.storage_base = storage_base
        self.snapshot_name = snapshot_name
        self.sif_path = sif_path
        self.vm_image_path = vm_image_path
        self._host_key = self.ssh_host or "local"
        self._warm_pool_slot_fd: Optional[int] = None
        self._disabled_reason: Optional[str] = None

        # Unlimited remains the default for the current high-parallelism
        # pipeline, but an explicitly configured per-host safety cap must be
        # enforced.  The flock-backed slot is released by shutdown or process
        # death, so a crashed launcher cannot strand admission state.
        slot_limit_env = "GT_ROLLOUT_WARM_POOL_MAX_CONCURRENT_PER_HOST"
        raw_slot_limit = os.environ.get(slot_limit_env, "").strip()
        if not raw_slot_limit:
            self._warm_pool_slot_limit = 0
        else:
            try:
                self._warm_pool_slot_limit = int(raw_slot_limit)
            except ValueError:
                self._warm_pool_slot_limit = -1
            if self._warm_pool_slot_limit < 0:
                self._disabled_reason = (
                    f"invalid {slot_limit_env}={raw_slot_limit!r}; "
                    "refusing unlimited warm-pool admission"
                )
        if self._warm_pool_slot_limit > 0 and self._disabled_reason is None:
            self._warm_pool_slot_fd = try_acquire_slot(
                self._host_key,
                kind="warm-pool",
                max_concurrent=self._warm_pool_slot_limit,
            )
            if self._warm_pool_slot_fd is None:
                self._disabled_reason = (
                    "host warm-pool budget exhausted "
                    f"(host={self._host_key}, limit={self._warm_pool_slot_limit})"
                )
            else:
                logger.info(
                    "Warm pool: acquired host slot on %s (%d concurrent pools max)",
                    self._host_key,
                    self._warm_pool_slot_limit,
                )

        # Per-VM state (populated via register_vms after step 1's cold launch)
        self._pids: List[str] = []
        self._port_pairs: List[Tuple[int, int]] = []  # (server_port, monitor_port)
        self._qga_ports: List[int] = []  # optional QGA port per warm VM
        self._qmp_ports: List[int] = []  # optional QMP port per warm VM
        self._disk_paths: List[str] = []  # current qcow2 path per VM
        self._owned_disk_paths: set[str] = set()
        self._warm_overlay_dirs: set[str] = set()
        self._reload_generation: int = 0
        self._is_warm: bool = False
        self._vmstate_path: Optional[str] = None
        self._overlay_registry = OverlayRegistry()

        # SSH ControlMaster: persistent TCP connection for multiplexing
        self._ssh_control_path: Optional[str] = None
        if self.ssh_host and self.is_available:
            self._ssh_control_path = f"/tmp/warm_pool_ssh_{os.getpid()}_{id(self)}"
            self._init_ssh_control_master()

        # Persistent telnet sessions per VM (keyed by monitor_port)
        self._hmp_sessions: Dict[int, telnetlib.Telnet] = {}
        self._hmp_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def is_warm(self) -> bool:
        return self._is_warm and len(self._pids) > 0

    @property
    def is_available(self) -> bool:
        return self._disabled_reason is None

    @property
    def vm_count(self) -> int:
        return len(self._pids)

    @property
    def port_pairs(self) -> List[Tuple[int, int]]:
        return list(self._port_pairs)

    @property
    def qga_ports(self) -> List[int]:
        return list(self._qga_ports)

    @property
    def qmp_ports(self) -> List[int]:
        return list(self._qmp_ports)

    @property
    def pids(self) -> List[str]:
        return list(self._pids)

    @property
    def disk_paths(self) -> List[str]:
        return list(self._disk_paths)

    def _get_overlay_registry(self) -> OverlayRegistry:
        registry = getattr(self, "_overlay_registry", None)
        if registry is None:
            registry = OverlayRegistry()
            self._overlay_registry = registry
        return registry

    # Host/HMP helpers split from this class.
    _init_ssh_control_master = _init_ssh_control_master_impl
    _ssh_args = _ssh_args_impl
    _stop_ssh_control_master = _stop_ssh_control_master_impl
    _run_on_host = _run_on_host_impl
    _run_on_host_nofail = _run_on_host_nofail_impl
    _qemu_img_cmd = _qemu_img_cmd_impl
    _get_hmp_session = _get_hmp_session_impl
    _hmp_commands = _hmp_commands_impl

    @staticmethod
    def _env_flag(name: str, default: bool = False) -> bool:
        return env_flag(name, default)

    def _serialize_vmstate_loads(self) -> bool:
        if self._env_flag("GT_ROLLOUT_SERIAL_VMSTATE_LOAD", False):
            return True
        if getattr(self, "_force_serial_vmstate_load", False):
            return True
        if self._configured_vmstate_device() is not None:
            # QMP snapshot-load switches active qcow2 metadata. Independent
            # QEMUs may overlap only with isolated per-candidate vmstate files.
            return not per_candidate_vmstate_copies_enabled()
        return False

    @staticmethod
    def _vmstate_load_stagger_s() -> float:
        raw = os.environ.get("GT_ROLLOUT_VMSTATE_LOAD_STAGGER_S", "0.15")
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return 0.15

    def _parallel_qga_requested(self) -> bool:
        return parallel_qga_requested()

    def _parallel_qga_strict(self) -> bool:
        return parallel_qga_strict()

    def _execute_action_via_qga(
        self,
        qga_port: int,
        action_code: str,
    ) -> None:
        execute_action_via_qga_for_owner(self, QGAGuestAgent, qga_port, action_code)

    # Guest-side probes split from this class.
    _warm_qemu_screenshot_enabled = _warm_qemu_screenshot_enabled_impl
    _qmp_port_for_idx = _qmp_port_for_idx_impl
    _http_screenshot_bytes = _http_screenshot_bytes_impl
    _qmp_screenshot_bytes = _qmp_screenshot_bytes_impl
    _warm_screenshot_bytes = _warm_screenshot_bytes_impl
    _screenshot_hash = _screenshot_hash_impl
    _warm_screenshot_hash = _warm_screenshot_hash_impl
    _strip_hmp_ansi = staticmethod(_strip_hmp_ansi_impl)
    _hmp_info_status = _hmp_info_status_impl
    _wait_for_guest_recovery = _wait_for_guest_recovery_impl

    def _load_snapshot_via_qmp(
        self,
        idx: int,
        qmp_port: int,
        serialize: Optional[bool] = None,
        vmstate_path: Optional[str] = None,
    ) -> None:
        timeout = float(os.environ.get("GT_ROLLOUT_QMP_LOAD_TIMEOUT", "180"))
        if self._configured_vmstate_device() and not vmstate_path:
            raise RuntimeError(
                f"warm VM {idx} requires an isolated per-candidate vmstate "
                "path; refusing to attach the shared external vmstate"
            )
        if self._configured_vmstate_device():
            validate_candidate_vmstate_paths(
                self,
                [vmstate_path],
                1,
                log_label=f"warm VM {idx}",
            )
        if serialize is None:
            serialize = self._serialize_vmstate_loads()
        mgr = QMPQEMUSnapshotManager(
            host="localhost",
            port=int(qmp_port),
            ssh_host=self.ssh_host,
            timeout=10.0,
        )
        try:
            mgr.connect()
            lock = _VMSTATE_LOAD_LOCK if serialize else contextlib.nullcontext()
            with lock:
                try:
                    self._ensure_vmstate_blockdev(mgr, vmstate_path=vmstate_path)
                    mgr.loadvm(
                        self.snapshot_name,
                        timeout=timeout,
                        include_vmstate_device=True,
                    )
                finally:
                    if self._configured_vmstate_device() and vmstate_path:
                        self._detach_vmstate_blockdev(mgr)
        finally:
            mgr.close()

    @staticmethod
    def _configured_vmstate_device() -> Optional[str]:
        device = os.environ.get("OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE", "").strip()
        return device or None

    def _configured_vmstate_path(self) -> Optional[str]:
        vmstate_dir = os.environ.get("OSWORLD_QMP_VMSTATE_DIR", "").strip()
        if vmstate_dir:
            return os.path.join(vmstate_dir, "vmstate.qcow2")
        return self._vmstate_path

    def _candidate_vmstate_copy_dir(self) -> Optional[str]:
        master = self._configured_vmstate_path()
        if not master:
            return None
        return candidate_vmstate_copy_root(master)

    def _prepare_candidate_vmstate_copies(self, k: int) -> List[str]:
        return prepare_candidate_vmstate_copies(
            self,
            k,
            copy_dir_prefix=(
                f"warm_{self._pool_artifact_token()}_{self._reload_generation}"
            ),
            log_label="Warm reload",
        )

    def _cleanup_candidate_vmstate_copies(self, paths: List[str]) -> None:
        cleanup_candidate_vmstate_copies(self, paths)

    def _validate_candidate_vmstate_paths(
        self,
        paths: List[str],
        k: int,
        *,
        log_label: str,
    ) -> None:
        validate_candidate_vmstate_paths(self, paths, k, log_label=log_label)

    def _ensure_vmstate_blockdev(
        self,
        mgr: QMPQEMUSnapshotManager,
        vmstate_path: Optional[str] = None,
    ) -> bool:
        return ensure_owner_vmstate_blockdev(self, mgr, vmstate_path=vmstate_path)

    def _detach_vmstate_blockdev(self, mgr: QMPQEMUSnapshotManager) -> None:
        detach_owner_vmstate_blockdev(self, mgr)

    # ------------------------------------------------------------------
    # qcow2 helpers
    # ------------------------------------------------------------------

    def _compact_qcow2(self, src: str, dst: str) -> bool:
        """Compact a qcow2 using qemu-img convert.

        Produces a freshly-laid-out qcow2 (canonical L1/L2 offsets) with the
        same backing_file as the source. Required so that FICLONEing into
        warm VMs' disks doesn't desync QEMU's cached metadata.
        """
        if not self.sif_path or not self.vm_image_path:
            return False
        try:
            bind_backing = f"{self.vm_image_path}:/System.qcow2:ro"
            src_dir = os.path.dirname(src)
            dst_dir = os.path.dirname(dst)
            binds = f"--bind {shlex.quote(src_dir)}"
            if dst_dir != src_dir:
                binds += f" --bind {shlex.quote(dst_dir)}"
            cmd = (
                f"apptainer exec {binds}"
                f" --bind {shlex.quote(bind_backing)}"
                f" {shlex.quote(self.sif_path)}"
                f" qemu-img convert -O qcow2 -S 0 -W"
                f" -o backing_file=/System.qcow2,backing_fmt=qcow2"
                f" {shlex.quote(src)} {shlex.quote(dst)}"
            )
            self._run_on_host(cmd, timeout=60)
            return True
        except Exception as e:
            logger.warning("qemu-img convert failed: %s", e)
            return False

    # ------------------------------------------------------------------
    # Register VMs from step 1's cold launch
    # ------------------------------------------------------------------

    def register_vms(
        self,
        pids: List[str],
        port_pairs: List[Tuple[int, int]],
        disk_paths: List[str],
        qga_ports: Optional[List[int]] = None,
        qmp_ports: Optional[List[int]] = None,
        vmstate_path: Optional[str] = None,
    ) -> bool:
        """Transfer VMs from ParallelRolloutManager to warm pool ownership."""
        if self._disabled_reason:
            logger.info("Warm pool unavailable: %s", self._disabled_reason)
            return False
        self._pids = list(pids)
        self._port_pairs = list(port_pairs)
        if qga_ports and len(qga_ports) == len(port_pairs):
            self._qga_ports = list(qga_ports)
        else:
            if qga_ports:
                logger.warning(
                    "Warm pool: ignoring %d QGA ports for %d VMs",
                    len(qga_ports),
                    len(port_pairs),
                )
            self._qga_ports = []
        if qmp_ports and len(qmp_ports) == len(port_pairs):
            self._qmp_ports = list(qmp_ports)
        else:
            if qmp_ports:
                logger.warning(
                    "Warm pool: ignoring %d QMP ports for %d VMs",
                    len(qmp_ports),
                    len(port_pairs),
                )
            self._qmp_ports = []
        self._disk_paths = list(disk_paths)
        if vmstate_path:
            self._vmstate_path = vmstate_path
        self._owned_disk_paths.update(disk_paths)
        registry = self._get_overlay_registry()
        for idx, disk in enumerate(disk_paths):
            registry.register(disk, role="warm-disk", owned=True)
            if idx < len(pids):
                registry.bind_pid(disk, pids[idx])
        self._is_warm = True
        logger.info(
            "Warm pool: registered %d VMs (ports: %s, qga_ports: %s, qmp_ports: %s)",
            len(pids),
            [(sp, mp) for sp, mp in port_pairs],
            self._qga_ports,
            self._qmp_ports,
        )
        return True

    # Warm reload orchestration split from this class.
    _pool_artifact_token = _pool_artifact_token_impl
    _warm_overlay_dir = _warm_overlay_dir_impl
    warm_reload = warm_reload_impl
    resume_prefetched_candidates = resume_prefetched_candidates_impl
    _ensure_ficlone_helper = _ensure_ficlone_helper_impl
    _reload_parallel = _reload_parallel_impl

    # ------------------------------------------------------------------
    # Execute actions on warm VMs (parallel HTTP)
    # ------------------------------------------------------------------

    def prepare_state0(
        self,
        idx: int,
        *,
        initial_frame: Optional[bytes] = None,
    ) -> Tuple[Optional[bytes], Dict]:
        """Capture follow-up State 0 without occupying the policy thread."""
        ct: Dict = make_candidate_timing()
        if idx < 0 or idx >= len(self._pids):
            ct["skipped"] = True
            return None, ct

        server_port = self._port_pairs[idx][0]
        qga_port = self._qga_ports[idx] if idx < len(self._qga_ports) else None
        replay_state0_cursor(
            self,
            idx,
            qga_port,
            self._execute_action_via_qga,
            base_url=f"http://{getattr(self, 'ssh_host', None) or 'localhost'}:{server_port}",
        )
        t0_state0 = time.time()
        state0_screenshot = capture_stable_state0(
            lambda: self._warm_screenshot_bytes(idx, server_port),
            timing=ct,
            initial_frame=initial_frame,
        )
        ct["state0_capture_s"] = time.time() - t0_state0
        if state0_screenshot is None:
            ct["skipped"] = True
            logger.warning("Warm pool VM %d: state0 screenshot unavailable", idx)
        return state0_screenshot, ct

    def _run_candidate(
        self,
        idx: int,
        action: Dict,
        *,
        prepared_state0: Optional[Tuple[Optional[bytes], Dict]] = None,
    ) -> Tuple[Optional[bytes], Optional[bytes], Dict]:
        http_host = self.ssh_host or "localhost"
        server_port = self._port_pairs[idx][0]
        base_url = f"http://{http_host}:{server_port}"
        action_code = action.get("action", "") if isinstance(action, dict) else ""
        is_app_launch = (
            bool(action.get("is_app_launch", False))
            if isinstance(action, dict)
            else False
        )
        if prepared_state0 is None:
            state0_screenshot, ct = self.prepare_state0(idx)
            # Initial candidate capture is synchronous and therefore fully blocks.
            ct["state0_wait_s"] = float(ct.get("state0_capture_s", 0.0) or 0.0)
        else:
            state0_screenshot, prepared_timing = prepared_state0
            ct = make_candidate_timing()
            if isinstance(prepared_timing, dict):
                ct.update(prepared_timing)
            state0_screenshot = refresh_prepared_state0(
                state0_screenshot,
                lambda: self._warm_screenshot_bytes(idx, server_port),
                timing=ct,
            )

        if state0_screenshot is None:
            ct["skipped"] = True
            return None, None, ct

        # Log pre-action hash + HMP status (diagnostic for screenshot race)
        pre_hash = (
            hashlib.md5(state0_screenshot).hexdigest()[:8]
            if state0_screenshot
            else None
        )
        hmp_st = self._hmp_info_status(self._port_pairs[idx][1])
        logger.info(
            "Warm VM %d pre-action: hash=%s hmp=%s action=%r",
            idx,
            pre_hash,
            hmp_st[:40],
            (action_code or "")[:60],
        )

        qga_port = self._qga_ports[idx] if idx < len(self._qga_ports) else None
        launch_kwargs = {"is_app_launch": True} if is_app_launch else {}
        return execute_action_and_capture_post(
            idx=idx,
            base_url=base_url,
            action_code=action_code,
            state0_screenshot=state0_screenshot,
            timing=ct,
            qga_port=qga_port,
            qga_requested=self._parallel_qga_requested(),
            qga_strict=self._parallel_qga_strict(),
            execute_via_qga=self._execute_action_via_qga,
            settle_label=f"warm VM {idx}",
            settle_screenshot_getter=(
                lambda: self._warm_screenshot_bytes(
                    idx,
                    server_port,
                    timeout=5.0,
                )
            ),
            post_screenshot_getter=(
                lambda timeout=10.0: self._warm_screenshot_bytes(
                    idx,
                    server_port,
                    timeout=timeout,
                )
            ),
            log_prefix="Warm pool VM",
            pre_hash=pre_hash,
            settle_fn=settle_rollout_vm,
            **launch_kwargs,
        )

    def execute_action(
        self,
        idx: int,
        action: Dict,
        *,
        prepared_state0: Optional[Tuple[Optional[bytes], Dict]] = None,
    ) -> Tuple[Optional[bytes], Optional[bytes], Dict]:
        """Execute one action on one warm VM and capture its post-action state."""
        if idx < 0 or idx >= len(self._pids):
            return None, None, make_candidate_timing(skipped=True)
        if prepared_state0 is None:
            return self._run_candidate(idx, action)
        return self._run_candidate(
            idx,
            action,
            prepared_state0=prepared_state0,
        )

    def execute_actions(
        self,
        actions: List[Dict],
    ) -> List[Tuple[Optional[bytes], Optional[bytes], Dict]]:
        """Execute K actions on K warm VMs in parallel.

        Returns ``(state0_screenshot, state1_screenshot, candidate_timing)`` per candidate.
        """
        k = min(len(actions), len(self._pids))
        if k == 0:
            return []

        manager_timing = make_parallel_manager_timing()
        self._last_manager_timing = manager_timing
        results: List[Tuple[Optional[bytes], Optional[bytes], Dict]] = [
            (None, None, make_candidate_timing(skipped=True)) for _ in range(k)
        ]

        t_phase = time.time()
        with ThreadPoolExecutor(max_workers=k) as executor:
            futures = {
                executor.submit(self._run_candidate, i, actions[i]): i for i in range(k)
            }
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    results[idx] = future.result()
                except Exception as e:
                    logger.error("Warm pool VM %d exception: %s", idx, e)
        add_parallel_timing(
            manager_timing,
            "parallel_candidate_workers_s",
            time.time() - t_phase,
        )

        success_count = sum(1 for _, post, _ in results if post is not None)
        logger.info("Warm pool: %d/%d screenshots captured", success_count, k)
        return results

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self) -> None:
        """Kill all warm VMs, close sessions, clean up files."""
        # Close persistent telnet sessions
        with self._hmp_lock:
            for tn in self._hmp_sessions.values():
                try:
                    tn.close()
                except Exception:
                    pass
            self._hmp_sessions.clear()

        # Kill QEMU processes
        if self._pids:
            reap_error: Optional[Exception] = None
            for attempt in range(2):
                try:
                    # Rebuild the ownership script for every attempt. The
                    # host-side probe must re-prove PID/artifact identity after
                    # a transient process-teardown race.
                    registry = self._get_overlay_registry()
                    listener_ports: list[int] = []
                    for server_port, monitor_port in self._port_pairs:
                        listener_ports.extend([server_port, monitor_port])
                    listener_ports.extend(self._qga_ports)
                    listener_ports.extend(self._qmp_ports)
                    self._run_on_host(
                        build_rollout_vm_reap_script(
                            self._pids,
                            registry.owned_paths(),
                            listener_ports,
                            pid_identities=registry.pid_identities(),
                        ),
                        timeout=REAP_HOST_TIMEOUT_S,
                    )
                    reap_error = None
                    break
                except Exception as e:
                    reap_error = e
                    if attempt == 0:
                        logger.warning(
                            "Warm pool shutdown: VM reap attempt failed; "
                            "retrying after transient teardown window: %s",
                            e,
                        )
                        time.sleep(0.2)
            if reap_error is not None:
                logger.error(
                    "Warm pool shutdown: VM reap failed; preserving owned disks: %s",
                    reap_error,
                )
                raise RuntimeError(
                    "Warm pool shutdown could not confirm QEMU exit; "
                    "owned disks were preserved"
                ) from reap_error

        # Clean up disk files
        registry = self._get_overlay_registry()
        for disk in registry.cleanup_order():
            self._run_on_host_nofail(f"rm -f {shlex.quote(disk)}")
        registry.clear()
        disk_paths = set(self._disk_paths)
        disk_paths.update(self._owned_disk_paths)
        for disk in disk_paths:
            self._run_on_host_nofail(f"rm -f {shlex.quote(disk)}")
        # Do not recursively remove storage-wide roots here. Another manager
        # can share the same storage_base, and an admission-denied pool owns no
        # files at all. Only remove directories this pool explicitly created.
        for warm_overlay_dir in self._warm_overlay_dirs:
            self._run_on_host_nofail(f"rm -rf {shlex.quote(warm_overlay_dir)}")

        # Remove FICLONE helper script
        if getattr(self, "_ficlone_helper", None):
            self._run_on_host_nofail(f"rm -f {shlex.quote(self._ficlone_helper)}")
            self._ficlone_helper = None

        # Stop SSH ControlMaster
        self._stop_ssh_control_master()

        slot_fd = getattr(self, "_warm_pool_slot_fd", None)
        if slot_fd is not None:
            try:
                os.close(slot_fd)
            except Exception:
                pass
            self._warm_pool_slot_fd = None

        self._pids.clear()
        self._port_pairs.clear()
        self._qga_ports.clear()
        self._qmp_ports.clear()
        self._disk_paths.clear()
        self._owned_disk_paths.clear()
        self._warm_overlay_dirs.clear()
        self._reload_generation = 0
        self._is_warm = False
        logger.info("Warm pool: shutdown complete")
