"""Lifecycle helpers for ParallelRolloutManager."""

import logging
import os
import shlex
import threading
import time
from typing import Dict, List, Optional, Tuple

from scripts.python.qemu import QEMUSnapshotManager

from .shared import (
    add_parallel_timing,
    env_flag,
    make_parallel_manager_timing,
    merge_parallel_timings,
    reset_state0_cursor_replay,
)
from .process_ownership import REAP_HOST_TIMEOUT_S, build_rollout_vm_reap_script


logger = logging.getLogger("desktopenv.agent")


class _WarmReloadPrefetch:
    """Cross-thread handoff for one exact-K warm reload."""

    def __init__(self, expected_k: int, snapshot_mgr) -> None:
        self.expected_k = expected_k
        self.snapshot_mgr = snapshot_mgr
        self.main_released = threading.Event()
        self.done = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.success = False
        self.error: Optional[BaseException] = None
        self.work_s = 0.0
        self.join_wait_s = 0.0
        self.main_wait_s = 0.0
        self.manager_timing: Dict[str, float] = {}


def _async_warm_reload_enabled() -> bool:
    """Default-on gate for policy-overlapped warm reload prefetch."""
    return os.environ.get("GT_ROLLOUT_ASYNC_WARM_RELOAD", "1") == "1"


def _warm_reload_prefetch_lock(self) -> threading.Lock:
    lock = getattr(self, "_warm_reload_prefetch_state_lock", None)
    if lock is None:
        lock = threading.Lock()
        self._warm_reload_prefetch_state_lock = lock
    return lock


def _warm_reload_main_disk(self) -> str:
    if self._base_qemu_args is None:
        self._base_qemu_args = self._extract_qemu_cmdline()
        self._disk_arg, self._disk_path, self._pflash_paths = self._identify_disk_files(
            self._base_qemu_args
        )
    return self._get_main_disk_host_path()


def start_warm_reload_prefetch(
    self,
    expected_k: int,
    main_snapshot_mgr,
) -> bool:
    """Start exact-K warm reload after savevm, before policy returns."""
    if not _async_warm_reload_enabled():
        return False
    pool = getattr(self, "_warm_pool", None)
    if not (
        self.warm_pool_enabled and pool is not None and pool.is_warm and expected_k > 1
    ):
        return False
    if expected_k != pool.vm_count:
        logger.info(
            "Warm prefetch: expected K=%d differs from pool K=%d; "
            "using synchronous rollout fallback",
            expected_k,
            pool.vm_count,
        )
        return False

    lock = _warm_reload_prefetch_lock(self)
    with lock:
        if getattr(self, "_warm_reload_prefetch", None) is not None:
            logger.warning("Warm prefetch: previous reload still pending; skipping")
            return False

    try:
        main_disk = _warm_reload_main_disk(self)
    except Exception as exc:
        logger.warning("Warm prefetch: main disk discovery failed: %s", exc)
        return False

    handle = _WarmReloadPrefetch(expected_k, main_snapshot_mgr)

    def _worker() -> None:
        started = time.time()
        try:
            logger.info("Warm prefetch: async reload of K=%d starting", expected_k)
            handle.success = bool(
                pool.warm_reload(
                    main_disk,
                    main_snapshot_mgr,
                    pause_after_recovery=True,
                    main_released_event=handle.main_released,
                )
            )
        except BaseException as exc:  # noqa: BLE001 - hand off to selection
            handle.error = exc
            logger.warning("Warm prefetch: async reload failed: %s", exc)
        finally:
            handle.work_s = time.time() - started
            handle.manager_timing = dict(
                getattr(pool, "_last_manager_timing", None) or {}
            )
            handle.main_released.set()
            handle.done.set()
            logger.info(
                "Warm prefetch: async reload finished success=%s work=%.2fs",
                handle.success,
                handle.work_s,
            )

    thread = threading.Thread(
        target=_worker,
        name="gt-rollout-async-warm-reload",
        daemon=True,
    )
    handle.thread = thread
    with lock:
        self._warm_reload_prefetch = handle
    thread.start()
    return True


def wait_warm_reload_prefetch_main_release(self) -> float:
    """Wait until candidate disk/vmstate inputs are copied from the main VM."""
    lock = _warm_reload_prefetch_lock(self)
    with lock:
        handle = getattr(self, "_warm_reload_prefetch", None)
    if handle is None:
        return 0.0

    started = time.time()
    handle.main_released.wait()
    waited = time.time() - started
    handle.main_wait_s += waited
    if waited > 0.05:
        logger.info("Warm prefetch: reference-main load waited %.2fs", waited)
    return waited


def _join_warm_reload_prefetch(self) -> Optional[_WarmReloadPrefetch]:
    lock = _warm_reload_prefetch_lock(self)
    with lock:
        handle = getattr(self, "_warm_reload_prefetch", None)
    if handle is None:
        return None

    started = time.time()
    if handle.thread is not None:
        handle.thread.join()
    handle.join_wait_s += time.time() - started
    if not handle.success:
        # Do not clear a failed handle while its candidate ownership is still
        # attached. Reap first; if reap fails, the handle and pool remain
        # available for final cleanup to retry.
        self._warm_pool_invalidated = True
        _shutdown_warm_pool(self, "failed warm prefetch")
    with lock:
        if getattr(self, "_warm_reload_prefetch", None) is handle:
            self._warm_reload_prefetch = None
    return handle


def _resume_prefetched_candidates(self, handle: _WarmReloadPrefetch) -> bool:
    if not handle.success:
        self._warm_pool_invalidated = True
        _shutdown_warm_pool(self, "failed warm prefetch")
        return False
    pool = getattr(self, "_warm_pool", None)
    resume = getattr(pool, "resume_prefetched_candidates", None)
    try:
        resumed = pool is not None and callable(resume) and bool(resume())
    except Exception as exc:
        logger.warning("Warm prefetch: candidate resume failed: %s", exc)
        resumed = False
    if not resumed:
        if pool is not None:
            _shutdown_warm_pool(self, "prefetched candidate resume failure")
        return False
    return True


def discard_warm_reload_prefetch(
    self,
    *,
    resume_candidates: bool = True,
) -> None:
    """Drain unused prefetch so paused VMs cannot leak across control paths."""
    handle = _join_warm_reload_prefetch(self)
    if handle is None or not handle.success:
        return
    if resume_candidates and not _resume_prefetched_candidates(self, handle):
        logger.warning("Warm prefetch: failed to resume discarded candidate pool")


# ------------------------------------------------------------------
# Warm pool helpers
# ------------------------------------------------------------------


def _clear_local_pool_aliases(self) -> None:
    """Drop manager aliases after ownership returns to the pool or host."""
    for attr in (
        "_rollout_pids",
        "_port_pairs",
        "_qga_ports",
        "_qmp_ports",
        "_overlay_disks",
    ):
        value = getattr(self, attr, None)
        if hasattr(value, "clear"):
            value.clear()
        else:
            setattr(self, attr, [])


def _shutdown_warm_pool(self, reason: str = "") -> None:
    """Destroy the current pool and forget it only after shutdown succeeds."""
    pool = getattr(self, "_warm_pool", None)
    if pool is None:
        return
    if reason:
        logger.info("Parallel rollout: shutting down warm pool (%s)", reason)
    try:
        pool.shutdown()
    except BaseException:
        # Keep manager/pool ownership attached for a later bounded retry. A
        # failed reap must never leave this manager eligible for reuse.
        self._warm_pool_invalidated = True
        raise
    if getattr(self, "_warm_pool", None) is pool:
        self._warm_pool = None
    _clear_local_pool_aliases(self)


def _warm_action_results_are_healthy(results, expected_k: int) -> bool:
    """Require every warm candidate to execute and produce both captures."""
    if not isinstance(results, (list, tuple)) or len(results) != expected_k:
        return False
    for result in results:
        if not isinstance(result, (list, tuple)) or len(result) < 2:
            return False
        state0_screenshot, post_screenshot = result[:2]
        if state0_screenshot is None or post_screenshot is None:
            return False
    return True


def _warm_failure_fallback(self, actions, main_snapshot_mgr, reason: str, error=None):
    """Destroy warm ownership, then either cold-fallback or preserve shutdown."""
    _shutdown_warm_pool(self, reason)
    if error is not None and (
        isinstance(error, (KeyboardInterrupt, SystemExit))
        or error.__class__.__name__ == "WorkerShutdown"
    ):
        raise error
    return self.rollout(actions, main_snapshot_mgr, defer_cleanup=False)


def _register_warm_pool(self) -> bool:
    """Register the current rollout VMs as a warm pool (call after first cold step)."""
    from .warm_vm_pool import WarmVMPool

    existing_pool = getattr(self, "_warm_pool", None)
    if (
        existing_pool is not None
        and hasattr(existing_pool, "is_warm")
        and not existing_pool.is_warm
    ):
        # A failed warm reload/repair has already shut this object down. Do not
        # re-register new cold VMs into an object whose ownership was invalidated.
        self._warm_pool = None

    if not self._rollout_pids or not self._port_pairs or not self._overlay_disks:
        logger.warning("Cannot register warm pool: no rollout VMs to register")
        return False

    if self._warm_pool is None:
        self._warm_pool = WarmVMPool(
            ssh_host=self.ssh_host,
            storage_base=self.storage_base,
            snapshot_name=self.snapshot_name,
            sif_path=self.sif_path,
            vm_image_path=self.vm_image_path,
        )
        self._warm_pool._warm_pool_artifact_token = self._rollout_artifact_token()

    # State0 cursor replay bookkeeping follows VM ownership. In particular,
    # cold capture can mark an epoch on the manager before these live VMs are
    # transferred to the warm pool for later horizon/cross-step execution.
    applied = getattr(self, "_state0_cursor_sync_applied", None)
    if not isinstance(applied, dict):
        applied = getattr(self._warm_pool, "_state0_cursor_sync_applied", None)
    if not isinstance(applied, dict):
        applied = {}
    self._state0_cursor_sync_applied = applied
    self._warm_pool._state0_cursor_sync_applied = applied
    for attr in ("_state0_cursor_position", "_state0_cursor_sync_epoch"):
        if hasattr(self, attr):
            setattr(self._warm_pool, attr, getattr(self, attr))

    if not self._warm_pool.register_vms(
        pids=self._rollout_pids,
        port_pairs=self._port_pairs,
        disk_paths=self._overlay_disks,
        qga_ports=getattr(self, "_qga_ports", []),
        qmp_ports=getattr(self, "_qmp_ports", []),
        vmstate_path=self._configured_vmstate_path(),
    ):
        logger.info(
            "Parallel rollout: warm pool unavailable on %s; falling back to cold cleanup",
            self.ssh_host or "local",
        )
        _shutdown_warm_pool(self, "warm pool registration failure")
        return False
    # Clear local references — warm pool owns them now
    self._rollout_pids = []
    self._port_pairs = []
    self._qga_ports = []
    self._qmp_ports = []
    self._overlay_disks = []
    logger.info("Parallel rollout: VMs transferred to warm pool")
    return True


def finalize_after_parallel_horizon(self) -> bool:
    """Transfer live horizon VMs to warm-pool ownership after depth>1 rollout."""
    horizon_failures = getattr(self, "_candidate_horizon_failed", []) or []
    if any(bool(failed) for failed in horizon_failures):
        logger.warning(
            "Parallel rollout: refusing warm-pool retention after horizon "
            "capture failure; destroying candidate ownership"
        )
        self._warm_pool_invalidated = True
        self.cleanup_all()
        return False
    if self._warm_pool is not None and self._warm_pool.is_warm:
        return True
    if not self.warm_pool_enabled:
        return False
    manager_timing = getattr(self, "_last_rollout_manager_timing", None)
    t_phase = time.time()
    repair_failures = getattr(self, "_candidate_repair_failed", []) or []
    execution_failures = getattr(self, "_candidate_execution_failed", []) or []
    horizon_failures = getattr(self, "_candidate_horizon_failed", []) or []
    candidate_failures = [
        (bool(repair_failures[idx]) if idx < len(repair_failures) else False)
        or (bool(execution_failures[idx]) if idx < len(execution_failures) else False)
        or (bool(horizon_failures[idx]) if idx < len(horizon_failures) else False)
        for idx in range(
            max(
                len(repair_failures),
                len(execution_failures),
                len(horizon_failures),
            )
        )
    ]
    pids = list(getattr(self, "_rollout_pids", []) or [])
    port_pairs = list(getattr(self, "_port_pairs", []) or [])
    overlay_disks = list(getattr(self, "_overlay_disks", []) or [])
    incomplete_slots = (
        any(bool(failed) for failed in candidate_failures)
        or not pids
        or len(pids) != len(port_pairs)
        or len(pids) != len(overlay_disks)
        or any(not str(pid).strip() for pid in pids)
    )
    if incomplete_slots:
        logger.warning(
            "Parallel rollout: refusing warm-pool registration with incomplete "
            "candidate slots; cleaning up candidate VMs"
        )
        try:
            self._kill_rollout_vms()
        except Exception as exc:
            # Preserve overlays when ownership has not been safely reaped.
            # cleanup_all() can retry the reap later.
            self._warm_pool_invalidated = True
            logger.error(
                "Parallel rollout: failed to reap incomplete horizon candidates: %s",
                exc,
            )
            if isinstance(manager_timing, dict):
                add_parallel_timing(
                    manager_timing,
                    "parallel_finalize_s",
                    time.time() - t_phase,
                )
            return False
        try:
            self._cleanup_overlays()
        except Exception as exc:
            logger.error(
                "Parallel rollout: failed to clean incomplete horizon overlays: %s",
                exc,
            )
        if isinstance(manager_timing, dict):
            add_parallel_timing(
                manager_timing,
                "parallel_finalize_s",
                time.time() - t_phase,
            )
        return False
    registered = self._register_warm_pool()
    if not registered:
        self._kill_rollout_vms()
        self._cleanup_overlays()
    if isinstance(manager_timing, dict):
        add_parallel_timing(
            manager_timing,
            "parallel_finalize_s",
            time.time() - t_phase,
        )
    return registered


def prepare_for_task_reuse(self, **kwargs) -> bool:
    """Rebind an existing manager only when its ownership identity is safe."""
    if not getattr(self, "warm_pool_enabled", False):
        return False
    if not getattr(self, "warm_pool_reuse_tasks", False):
        return False
    try:
        reusable = bool(self.rebind_for_task(**kwargs))
    except Exception as exc:
        logger.warning("Parallel rollout: task rebind raised: %s", exc)
        reusable = False
    if reusable:
        return True

    # Rebind rejection means ownership/configuration is no longer proven. Do
    # not leave old candidates for the replacement manager to race with.
    self.cleanup_all()
    return False


def _rollout_warm(
    self,
    actions: List[Dict],
    main_snapshot_mgr,
) -> List[Tuple[Optional[bytes], Optional[bytes], Dict]]:
    """Execute rollout using warm pool (disk swap + loadvm instead of full boot)."""
    t0 = time.time()
    manager_timing = make_parallel_manager_timing()
    self._last_rollout_manager_timing = manager_timing
    k = len(actions)

    # Join policy-overlapped prefetch, if one was launched after async savevm.
    prefetch = _join_warm_reload_prefetch(self)

    # A failed async generation is never eligible for a second chance: its
    # candidate VMs may be paused or only partially restored. Destroy them and
    # let the existing cold path create a known-good generation.
    if prefetch is not None and not prefetch.success:
        logger.warning("Warm prefetch failed; destroying candidate pool")
        _shutdown_warm_pool(self, "warm prefetch failure")
        return self.rollout(actions, main_snapshot_mgr, defer_cleanup=False)

    pool = getattr(self, "_warm_pool", None)
    if pool is None:
        return self.rollout(actions, main_snapshot_mgr, defer_cleanup=False)

    # Ensure QEMU cmdline is extracted (need main disk path)
    t_phase = time.time()
    try:
        main_disk = _warm_reload_main_disk(self)
    except Exception as exc:
        logger.warning("Warm rollout: main disk discovery failed: %s", exc)
        _shutdown_warm_pool(self, "main disk discovery failure")
        return self.rollout(actions, main_snapshot_mgr, defer_cleanup=False)
    add_parallel_timing(
        manager_timing,
        "parallel_qemu_cmd_s",
        time.time() - t_phase,
    )

    # Handle VM count mismatch: if K changed, fall back to cold
    if k != pool.vm_count:
        if prefetch is not None and prefetch.success:
            _resume_prefetched_candidates(self, prefetch)
        logger.info(
            "Warm rollout: K changed (%d -> %d), falling back to cold launch",
            pool.vm_count,
            k,
        )
        _shutdown_warm_pool(self, "candidate K mismatch")
        return self.rollout(actions, main_snapshot_mgr, defer_cleanup=False)

    # Warm reload: consume prefetched paused VMs or use existing sync path.
    prefetched = bool(
        prefetch is not None
        and prefetch.expected_k == k
        and prefetch.snapshot_mgr is main_snapshot_mgr
    )
    if prefetch is not None and not prefetched:
        logger.info(
            "Warm prefetch: actual K or snapshot manager changed; "
            "discarding warm pool and using cold fallback"
        )
        if prefetch.success:
            _resume_prefetched_candidates(self, prefetch)
        _shutdown_warm_pool(self, "prefetch identity mismatch")
        return self.rollout(actions, main_snapshot_mgr, defer_cleanup=False)
    if prefetched:
        merge_parallel_timings(manager_timing, prefetch.manager_timing)
        ok = prefetch.success and _resume_prefetched_candidates(self, prefetch)
        logger.info(
            "Warm rollout: prefetch work=%.1fs selection_wait=%.1fs "
            "main_release_wait=%.1fs",
            prefetch.work_s,
            prefetch.join_wait_s,
            prefetch.main_wait_s,
        )
    else:
        try:
            ok = bool(pool.warm_reload(main_disk, main_snapshot_mgr))
        except Exception as exc:
            logger.warning("Warm reload raised; using cold fallback: %s", exc)
            ok = False
        merge_parallel_timings(
            manager_timing,
            getattr(pool, "_last_manager_timing", None),
        )
    if not ok:
        logger.warning(
            "Warm %sreload failed, falling back to cold launch",
            "prefetch " if prefetched else "",
        )
        # warm_reload normally shuts itself down on failure; the explicit
        # shutdown also covers failed prefetch/test/dynamic implementations.
        _shutdown_warm_pool(self, "warm restore failure")
        return self.rollout(actions, main_snapshot_mgr, defer_cleanup=False)

    # loadvm restores a fresh input/display generation. Do not let an applied
    # entry from the prior generation suppress cursor replay if the latest main
    # cursor probe reused the same epoch.
    reset_state0_cursor_replay(self._warm_pool)

    # A restored guest carries TCP/socket state from savevm, while QEMU's
    # userspace network backend and remote peers keep moving forward.  Repair
    # every warm candidate before executing an action so rollout and live
    # Chrome do not start from different network/download states.
    from .warm_repair import normalize_restored_guests

    try:
        repaired = bool(normalize_restored_guests(pool))
    except Exception as exc:
        logger.warning("Warm post-load network repair raised: %s", exc)
        repaired = False
    if not repaired:
        logger.warning(
            "Warm post-load network repair failed, falling back to cold launch"
        )
        _shutdown_warm_pool(self, "guest repair failure")
        return self.rollout(actions, main_snapshot_mgr, defer_cleanup=False)

    reload_time = time.time() - t0
    if prefetched:
        logger.info(
            "Warm rollout: prefetched handoff+repair took %.1fs (work %.1fs)",
            reload_time,
            prefetch.work_s,
        )
    else:
        logger.info("Warm rollout: reload took %.1fs (vs ~28s cold boot)", reload_time)

    # Execute actions on warm VMs. A failed candidate must never remain
    # registered: its action or post-capture state can be stale even when the
    # other candidates completed successfully.
    try:
        results = pool.execute_actions(actions)
    except BaseException as exc:
        logger.warning(
            "Warm candidate execution raised; destroying pool before cold fallback: %s",
            exc,
        )
        return _warm_failure_fallback(
            self,
            actions,
            main_snapshot_mgr,
            "candidate execution failure",
            error=exc,
        )
    if not _warm_action_results_are_healthy(results, k):
        logger.warning(
            "Warm candidate execution/post-capture failed; destroying pool "
            "before cold fallback"
        )
        return _warm_failure_fallback(
            self,
            actions,
            main_snapshot_mgr,
            "candidate action or post-capture failure",
        )
    merge_parallel_timings(
        manager_timing,
        getattr(pool, "_last_manager_timing", None),
    )

    total_time = time.time() - t0
    success_count = sum(1 for _, post, _ in results if post is not None)
    logger.info(
        "Warm rollout: %d/%d screenshots in %.1fs (reload: %.1fs)",
        success_count,
        k,
        total_time,
        reload_time,
    )

    # Update our port_pairs/overlay_disks references for chain_from_best
    self._port_pairs = pool.port_pairs
    self._qga_ports = pool.qga_ports
    self._qmp_ports = pool.qmp_ports
    self._overlay_disks = pool.disk_paths
    self._rollout_pids = pool.pids

    return results


# ------------------------------------------------------------------
# Cleanup
# ------------------------------------------------------------------


def _kill_rollout_vms(self) -> None:
    """Kill all rollout QEMU processes."""
    if not self._rollout_pids:
        return
    try:
        registry = getattr(self, "_overlay_registry", None)
        owned_paths = registry.owned_paths() if registry is not None else set()
        listener_ports: list[int] = []
        for server_port, monitor_port in getattr(self, "_port_pairs", []):
            listener_ports.extend([server_port, monitor_port])
        listener_ports.extend(getattr(self, "_qga_ports", []))
        listener_ports.extend(getattr(self, "_qmp_ports", []))
        self._run_on_host(
            build_rollout_vm_reap_script(
                self._rollout_pids,
                owned_paths,
                listener_ports,
                pid_identities=(
                    registry.pid_identities() if registry is not None else None
                ),
            ),
            timeout=REAP_HOST_TIMEOUT_S,
        )
    except Exception as e:
        logger.error(
            "Parallel rollout: VM reap failed; preserving owned disks: %s",
            e,
        )
        raise
    self._rollout_pids.clear()
    self._port_pairs.clear()
    if hasattr(self, "_qga_ports"):
        self._qga_ports.clear()
    if hasattr(self, "_qmp_ports"):
        self._qmp_ports.clear()
    if hasattr(self, "_overlay_disks"):
        self._overlay_disks.clear()


def _cleanup_overlays(self) -> None:
    """Remove overlay files."""
    registry = getattr(self, "_overlay_registry", None)
    if registry is not None:
        for path in registry.cleanup_order():
            self._run_on_host_nofail(f"rm -f {shlex.quote(path)}")
        registry.clear()
    if self._overlay_dir:
        self._run_on_host_nofail(f"rm -rf {shlex.quote(self._overlay_dir)}")
        self._overlay_dir = None


def cleanup_all(self, *, retain_warm_pool: bool = False) -> None:
    """Full cleanup, optionally retaining a healthy opted-in warm pool."""
    prefetch_pending = getattr(self, "_warm_reload_prefetch", None) is not None
    try:
        discard_warm_reload_prefetch(self, resume_candidates=False)
    except BaseException:
        self._warm_pool_invalidated = True
        raise

    pool = getattr(self, "_warm_pool", None)
    chain_pending = bool(
        getattr(getattr(self, "_chain_thread", None), "is_alive", lambda: False)()
        or getattr(self, "_chained_source", None) is not None
    )
    if (
        retain_warm_pool
        and not prefetch_pending
        and env_flag("GT_ROLLOUT_WARM_POOL", False)
        and env_flag("GT_ROLLOUT_WARM_POOL_REUSE_TASKS", False)
        and getattr(self, "warm_pool_enabled", False)
        and getattr(self, "warm_pool_reuse_tasks", False)
        and not getattr(self, "_warm_pool_invalidated", False)
        and pool is not None
        and getattr(pool, "is_warm", False)
        and not chain_pending
        and getattr(self, "_chain_error", None) is None
    ):
        logger.info("Parallel rollout: retaining healthy warm pool for next task")
        return

    try:
        # Shut down warm pool if active
        if pool is not None:
            _shutdown_warm_pool(self, "full cleanup")
        if hasattr(self, "_qga_ports"):
            self._qga_ports.clear()
        if hasattr(self, "_qmp_ports"):
            self._qmp_ports.clear()
        self._wait_for_chain()
        self._kill_rollout_vms()
        self._cleanup_overlays()
        # Clean up chained source
        if self._chained_source:
            self._run_on_host_nofail(f"rm -f {shlex.quote(self._chained_source)}")
            self._chained_source = None
        if hasattr(self, "_cleanup_retained_backing_sources"):
            self._cleanup_retained_backing_sources()
    except BaseException:
        self._warm_pool_invalidated = True
        raise


def invalidate_warm_pool(self, reason: str = "") -> None:
    """Fail closed by destroying all candidate ownership after a failure."""
    if reason:
        logger.warning("Parallel rollout: invalidating warm pool (%s)", reason)
    self._warm_pool_invalidated = True
    self.cleanup_all()


# ------------------------------------------------------------------
# Option 1: chain from VM_best
# ------------------------------------------------------------------


def chain_from_best(self, best_idx: int) -> None:
    """Start async chain: savevm on VM_best, keep its qcow2 for next step.

    Call this after rollout(defer_cleanup=True) and judge selection.
    Runs savevm in a background thread so it overlaps with env.step()
    and the next policy LLM call.
    """
    if best_idx < 0 or best_idx >= len(self._port_pairs):
        logger.warning("chain_from_best: invalid best_idx %d, cleaning up", best_idx)
        self.cleanup_step()
        return

    self._chain_error = None

    def _do_chain():
        try:
            self._chain_from_best_sync(best_idx)
        except Exception as e:
            logger.error("chain_from_best failed: %s", e)
            self._chain_error = e
            # Fallback: kill all VMs and clean up
            self._kill_rollout_vms()
            self._cleanup_overlays()
            if hasattr(self, "_cleanup_retained_backing_sources"):
                self._cleanup_retained_backing_sources()

    self._chain_thread = threading.Thread(target=_do_chain, daemon=True)
    self._chain_thread.start()


def _chain_from_best_sync(self, best_idx: int) -> None:
    """Synchronous chain: savevm on VM_best, selective cleanup."""
    server_port, monitor_port = self._port_pairs[best_idx]
    best_overlay = self._overlay_disks[best_idx]
    host = self.ssh_host or "localhost"

    logger.info(
        "Chain from VM_best: idx=%d monitor=%s:%d overlay=%s",
        best_idx,
        host,
        monitor_port,
        best_overlay,
    )

    # Save and verify VM_best before killing any VM or mutating any overlay.
    # QEMUSnapshotManager handles SSH forwarding, prompt-loss recovery, exact
    # snapshot verification, and guest resume without ever replaying savevm.
    t0 = time.time()
    snapshot_mgr = QEMUSnapshotManager(
        host="localhost",
        port=monitor_port,
        ssh_host=self.ssh_host,
    )
    try:
        snapshot_mgr.connect()
        snapshot_mgr.savevm(
            self.snapshot_name,
            balloon_target_mb=self.balloon_target_mb,
        )
        elapsed = time.time() - t0
        logger.info("Chain from VM_best: verified savevm done in %.1fs", elapsed)
    except Exception as e:
        logger.error("Chain from VM_best: savevm error: %s", e)
        raise
    finally:
        snapshot_mgr.close()

    # Kill all rollout VMs (state is saved to disk)
    self._kill_rollout_vms()

    # Clean up overlays EXCEPT VM_best's disk
    if self._overlay_dir:
        # Delete everything in the overlay dir except VM_best's file
        best_basename = os.path.basename(best_overlay)
        self._run_on_host_nofail(
            f"cd {shlex.quote(self._overlay_dir)} && "
            f"find . -name '*.qcow2' ! -name {shlex.quote(best_basename)} "
            f"-delete 2>/dev/null"
        )

    # Store VM_best's qcow2 as the source for next step
    self._chained_source = best_overlay
    logger.info("Chain from VM_best: chained source set to %s", best_overlay)


def _wait_for_chain(self) -> None:
    """Wait for background chain_from_best to complete."""
    if self._chain_thread and self._chain_thread.is_alive():
        logger.info("Waiting for chain_from_best to complete...")
        self._chain_thread.join()
    self._chain_thread = None


def is_chain_pending(self) -> bool:
    """Check if chain_from_best is still running (non-blocking)."""
    return (
        self._chain_thread is not None and self._chain_thread.is_alive()
    ) or self._chained_source is not None


def has_chained_source(self) -> bool:
    """Wait for chain to finish, then check if source is available."""
    self._wait_for_chain()
    return self._chained_source is not None and self._chain_error is None


def cleanup_step(self) -> None:
    """Clean up rollout VMs and overlays without chaining.

    Use this as fallback when chain_from_best() is not applicable.
    """
    self._kill_rollout_vms()
    self._cleanup_overlays()
    if hasattr(self, "_cleanup_retained_backing_sources"):
        self._cleanup_retained_backing_sources()
