"""GT-rollout snapshot lifecycle orchestration."""

from __future__ import annotations

import logging
import inspect
import os
import threading
import time

from mm_agents.gta1.gt_rollout.balloon import get_balloon_target
from mm_agents.gta1.gt_rollout.snapshot_chrome import (
    _maybe_drain_microtasks,
    _maybe_kill_network_service,
    _maybe_probe_timeticks,
    _maybe_quiesce_chrome,
)
from mm_agents.gta1.gt_rollout.snapshot_recovery import wait_for_vm_recovery
from mm_agents.gta1.gt_rollout.snapshot_safety import (
    SnapshotUnsafeError,
    probe_snapshot_safety,
    require_snapshot_safe,
)
from mm_agents.gta1.gt_rollout.parallel.shared import env_flag

logger = logging.getLogger("desktopenv.agent")


def _is_shutdown_exception(exc: BaseException) -> bool:
    """Identify owner-shutdown exceptions without importing worker modules."""
    return isinstance(exc, (KeyboardInterrupt, SystemExit)) or (
        exc.__class__.__name__ == "WorkerShutdown"
    )


# Lazy import to avoid import errors when not using GT rollout
_QEMUSnapshotManager = None


def get_snapshot_manager_class():
    global _QEMUSnapshotManager
    if _QEMUSnapshotManager is None:
        from scripts.python.qemu import QEMUSnapshotManager as _cls

        _QEMUSnapshotManager = _cls
    return _QEMUSnapshotManager


def _async_savevm_enabled() -> bool:
    """Env gate: default ON. Set GT_ROLLOUT_ASYNC_SAVEVM=0 to disable."""
    return os.environ.get("GT_ROLLOUT_ASYNC_SAVEVM", "1") == "1"


def _async_reference_state0_enabled() -> bool:
    """Default-on gate for policy-overlapped reference State0 capture."""
    return os.environ.get("GT_ROLLOUT_ASYNC_REF_STATE0", "1") == "1"


def _reference_state0_required() -> bool:
    """Match select_candidate's reference-load verification gate."""
    from mm_agents.gta1.gt_rollout.state_checks import (
        loadvm_state0_assertions_enabled,
    )

    return not (
        os.environ.get("GT_ROLLOUT_SKIP_STATE0_VERIFY", "1") == "1"
        and not loadvm_state0_assertions_enabled()
    )


def _maybe_start_warm_reload_prefetch(
    agent,
    snapshot_mgr,
    *,
    expected_k=None,
) -> None:
    """Launch exact-K warm reload once async savevm becomes immutable."""
    if getattr(agent, "adaptive_policy", False):
        if expected_k is None:
            return
    if expected_k is None:
        expected_k = getattr(agent, "num_needed_proposed_actions", 0)
    try:
        expected_k = int(expected_k or 0)
    except (TypeError, ValueError):
        return
    if expected_k <= 1:
        return
    parallel_mgr = getattr(agent, "_parallel_mgr", None)
    start = getattr(parallel_mgr, "start_warm_reload_prefetch", None)
    if not callable(start):
        return
    try:
        start(expected_k, snapshot_mgr)
    except Exception as exc:
        # Prefetch is optional. Selection retains its synchronous reload path.
        logger.warning("Warm prefetch: launch failed; using sync fallback: %s", exc)


def _invalidate_snapshot_after_failed_validation(
    agent,
    snapshot_mgr,
    snapshot_name: str,
) -> None:
    """Make a post-save safety failure unusable and delete it when possible."""
    agent._has_active_snapshot = False
    delete = getattr(snapshot_mgr, "delvm", None)
    if not callable(delete):
        logger.warning(
            "GT-Rollout: unsafe post-save snapshot %r has no delvm hook",
            snapshot_name,
        )
        return
    try:
        delete(snapshot_name)
    except Exception as exc:
        logger.warning(
            "GT-Rollout: failed to delete unsafe post-save snapshot %r: %s",
            snapshot_name,
            exc,
        )


def _validate_snapshot_after_save(agent, snapshot_mgr, snapshot_name: str) -> None:
    """Reject a snapshot if Snap became active during savevm."""
    result = probe_snapshot_safety(agent, force=True)
    if result.safe:
        return
    reason = result.reason or "unknown"
    _invalidate_snapshot_after_failed_validation(agent, snapshot_mgr, snapshot_name)
    raise SnapshotUnsafeError(reason)


def start_async_reference_state0(
    agent,
    snapshot_mgr,
    *,
    parallel_active: bool,
) -> bool:
    """Prefetch reference loadvm/recovery/settle while policy is running.

    Warm reload first copies all main-disk/vmstate inputs, exposed through its
    main-release barrier. Only then may this worker restore the reference main
    VM while candidate VMs continue loading independently. The settled frame is
    cached and the main VM is paused until selection consumes or discards it.
    """
    if not _async_reference_state0_enabled() or not _reference_state0_required():
        return False
    if snapshot_mgr is None or getattr(agent, "_controller", None) is None:
        return False
    if getattr(agent, "_async_ref_state0_thread", None) is not None:
        logger.warning("GT-Rollout: async reference State0 already in flight; skipping")
        return False

    snapshot_name = agent._snapshot_name
    agent._gt_rollout_parallel_active = bool(parallel_active)
    agent._async_ref_state0_error = None
    agent._async_ref_state0_frame = None
    agent._async_ref_state0_bg_elapsed = 0.0
    agent._async_ref_state0_wait_s = 0.0
    agent._async_ref_state0_pause_requested = True
    agent._async_ref_state0_paused = False
    agent._async_ref_state0_snapshot_mgr = snapshot_mgr

    def _worker() -> None:
        started = time.time()
        try:
            wait_for_main = getattr(
                getattr(agent, "_parallel_mgr", None),
                "wait_warm_reload_prefetch_main_release",
                None,
            )
            if callable(wait_for_main):
                wait_for_main()

            logger.info("GT-Rollout: async reference State0 restore starting")
            snapshot_mgr.loadvm(snapshot_name)
            frame = normalize_restored_main_state0(
                agent,
                snapshot_mgr=snapshot_mgr,
            )
            if frame is None:
                controller = getattr(agent, "_controller", None)
                capture = getattr(controller, "get_screenshot", None)
                if callable(capture):
                    frame = capture()
            if not frame:
                raise RuntimeError("reference State0 capture returned no frame")

            # Selection may still be waiting for policy. Freeze this restored
            # generation so guest timers/animations cannot drift before handoff.
            snapshot_mgr.stop_vm()
            agent._async_ref_state0_paused = True
            agent._async_ref_state0_frame = frame
        except BaseException as exc:  # noqa: BLE001 - surface on main thread
            agent._async_ref_state0_error = exc
            logger.warning(
                "GT-Rollout: async reference State0 failed; sync fallback pending: %s",
                exc,
            )
        finally:
            elapsed = time.time() - started
            agent._async_ref_state0_bg_elapsed = elapsed
            logger.info(
                "GT-Rollout: async reference State0 finished in %.2fs success=%s",
                elapsed,
                agent._async_ref_state0_error is None,
            )

    thread = threading.Thread(
        target=_worker,
        name="gt-rollout-async-reference-state0",
        daemon=True,
    )
    agent._async_ref_state0_thread = thread
    thread.start()
    return True


def consume_async_reference_state0(agent):
    """Join reference prefetch, resume main VM, return ``(started, frame)``."""
    thread = getattr(agent, "_async_ref_state0_thread", None)
    pause_requested = bool(getattr(agent, "_async_ref_state0_pause_requested", False))
    if thread is None and not pause_requested:
        return False, None

    started = time.time()
    if thread is not None:
        thread.join()
    agent._async_ref_state0_thread = None

    async_error = getattr(agent, "_async_ref_state0_error", None)
    resume_error = None
    if pause_requested:
        snapshot_mgr = (
            getattr(agent, "_async_ref_state0_snapshot_mgr", None)
            or agent._snapshot_mgr
        )
        resumed = False
        # cont_vm is idempotent. Issue it even when the worker failed before
        # stop_vm so error unwinding cannot strand a partially paused main VM.
        for attempt in range(2):
            try:
                snapshot_mgr.cont_vm()
                resumed = True
                resume_error = None
                break
            except BaseException as exc:  # noqa: BLE001 - surface below
                resume_error = exc
                if attempt == 0:
                    logger.warning(
                        "GT-Rollout: async reference main resume failed; "
                        "retrying once: %s",
                        exc,
                    )
        if resumed:
            agent._async_ref_state0_pause_requested = False
            agent._async_ref_state0_paused = False
            agent._async_ref_state0_snapshot_mgr = None

    wait_s = time.time() - started
    agent._async_ref_state0_wait_s = wait_s
    if async_error is not None:
        agent._async_ref_state0_error = None
        if resume_error is not None:
            logger.warning(
                "GT-Rollout: failed to resume main after reference error: %s",
                resume_error,
            )
        raise async_error
    if resume_error is not None:
        raise resume_error

    frame = getattr(agent, "_async_ref_state0_frame", None)
    agent._async_ref_state0_frame = None
    return True, frame


def discard_async_reference_state0(agent) -> None:
    """Drain an unused reference prefetch and always release its main pause."""
    try:
        consume_async_reference_state0(agent)
    except BaseException as exc:  # noqa: BLE001 - log, then fail closed
        logger.warning("GT-Rollout: discarded async reference State0 error: %s", exc)
        # A failed async State0 handoff may have left the main VM paused. The
        # caller must invalidate/destroy the warm pool and surface the error;
        # retaining or rebinding it would make paused ownership reusable.
        raise


def start_async_savevm(agent, *, expected_k=None) -> None:
    """Spawn a background thread that runs savevm, overlapped with policy LLM.

    No-op when any of these hold:
      - GT_ROLLOUT_ASYNC_SAVEVM != "1"
      - Agent already has an active snapshot (previous step reused)
      - Parallel manager has a chained source (skip-savevm fast path)
      - Snapshot manager or controller not wired up yet
      - A thread is already in flight (defensive)

    On success the caller picks up the work via ensure_snapshot_ready(),
    which joins the thread and re-raises any captured error.
    """
    if not _async_savevm_enabled():
        return
    if agent._has_active_snapshot:
        return
    if agent._parallel_mgr and agent._parallel_mgr.has_chained_source():
        return
    if not agent._snapshot_mgr or not agent._controller:
        return
    if agent._async_savevm_thread is not None:
        logger.warning(
            "GT-Rollout: start_async_savevm called with thread already in flight; skipping"
        )
        return

    # Admission probe is normally cached from predict(). Adaptive selection
    # may reach this point later, so re-check when the cache has expired.
    try:
        require_snapshot_safe(agent)
    except SnapshotUnsafeError as exc:
        logger.info("GT-Rollout: async savevm suppressed: %s", exc.reason)
        return

    # Capture the names we pass into the worker so thread-safety doesn't
    # depend on agent field mutation order.
    snapshot_name = agent._snapshot_name
    balloon_target_mb = get_balloon_target(agent)
    snapshot_mgr = agent._snapshot_mgr
    if expected_k is None:
        expected_k = getattr(agent, "num_needed_proposed_actions", 0)
    try:
        expected_k = int(expected_k or 0)
    except (TypeError, ValueError):
        expected_k = 0
    parallel_active = bool(getattr(agent, "_parallel_mgr", None) and expected_k > 1)

    def _worker():
        t0 = time.time()
        try:
            _maybe_quiesce_chrome(agent)
            _maybe_drain_microtasks(agent)
            _maybe_probe_timeticks(agent, "pre-savevm")
            logger.info("GT-Rollout: async savevm %s starting", snapshot_name)
            snapshot_mgr.savevm(
                snapshot_name,
                balloon_target_mb=balloon_target_mb,
                balloon_wait_s=12.0,
            )
            # Close the save-time race before any warm candidate or reference
            # VM can consume the snapshot. This is an immediate validation,
            # not an admission wait: a captured unsafe generation is discarded.
            _validate_snapshot_after_save(agent, snapshot_mgr, snapshot_name)
            _maybe_start_warm_reload_prefetch(
                agent,
                snapshot_mgr,
                expected_k=expected_k,
            )
            start_async_reference_state0(
                agent,
                snapshot_mgr,
                parallel_active=parallel_active,
            )
        except BaseException as e:  # noqa: BLE001 - must catch all to surface later
            agent._async_savevm_error = e
            logger.warning("GT-Rollout: async savevm failed in background: %s", e)
        finally:
            agent._async_savevm_bg_elapsed = time.time() - t0

    thread = threading.Thread(
        target=_worker, name="gt-rollout-async-savevm", daemon=True
    )
    agent._async_savevm_thread = thread
    thread.start()


def _snapshot_exists_on_manager(snapshot_mgr, snapshot_name: str) -> bool:
    """Best-effort check that the current QEMU instance has ``snapshot_name``."""
    if snapshot_mgr is None:
        return False
    exists = getattr(snapshot_mgr, "_snapshot_exists", None)
    if callable(exists):
        return bool(exists(snapshot_name))
    info_snapshots = getattr(snapshot_mgr, "info_snapshots", None)
    if callable(info_snapshots):
        return snapshot_name in str(info_snapshots(timeout=10.0))
    return False


def ensure_snapshot_ready(agent) -> None:
    """Ensure a VM snapshot is available.

    Order: already-active → chained source → async thread (if started) →
    sync savevm. The async path is the default when GT_ROLLOUT_ASYNC_SAVEVM=1;
    it was started at the top of predict() and we join it here, re-raising
    any error captured on the agent.
    """
    ensure_start = time.time()
    if agent._has_active_snapshot:
        require_snapshot_safe(agent, force=True)
        if _snapshot_exists_on_manager(agent._snapshot_mgr, agent._snapshot_name):
            agent._last_savevm_mode = "active-snapshot"
            agent._last_savevm_actual_s = 0.0
            agent._last_savevm_wait_s = time.time() - ensure_start
            return
        logger.warning(
            "GT-Rollout: active snapshot flag set but %r is missing on current VM; "
            "saving a fresh snapshot",
            agent._snapshot_name,
        )
        agent._has_active_snapshot = False
    if agent._parallel_mgr and agent._parallel_mgr.has_chained_source():
        require_snapshot_safe(agent, force=True)
        logger.info("GT-Rollout: using chained source (skip savevm)")
        agent._has_active_snapshot = True
        agent._last_savevm_mode = "chained-source"
        agent._last_savevm_actual_s = 0.0
        agent._last_savevm_wait_s = time.time() - ensure_start
        return

    # Async fast-path: a background savevm was started by predict().
    if agent._async_savevm_thread is not None:
        t0 = time.time()
        agent._async_savevm_thread.join()
        agent._async_savevm_wait_s = time.time() - t0
        agent._async_savevm_thread = None
        if agent._async_savevm_error is not None:
            err = agent._async_savevm_error
            agent._async_savevm_error = None
            raise err
        # The async worker probes after savevm and before it starts any warm
        # reload.  When async reference State0 is active, it has already loaded
        # and paused the main VM; probing that restored generation here causes
        # false transport failures.  Without async reference restore, keep the
        # pre-consumption check to cover policy inference time.
        if getattr(agent, "_async_ref_state0_thread", None) is None:
            require_snapshot_safe(agent, force=True)
        agent._has_active_snapshot = True
        agent._last_savevm_mode = "async"
        agent._last_savevm_actual_s = agent._async_savevm_bg_elapsed
        agent._last_savevm_wait_s = time.time() - ensure_start
        logger.info(
            "GT-Rollout: async savevm %s completed (bg=%.2fs, main thread waited=%.2fs)",
            agent._snapshot_name,
            agent._async_savevm_bg_elapsed,
            agent._async_savevm_wait_s,
        )
        wait_for_main = getattr(
            agent._parallel_mgr,
            "wait_warm_reload_prefetch_main_release",
            None,
        )
        if callable(wait_for_main):
            wait_for_main()
        return

    logger.info("GT-Rollout: savevm %s", agent._snapshot_name)
    # Slot gating now happens inside QEMUSnapshotManager.savevm/loadvm/delvm
    # so savevm, loadvm, and delvm all share a single per-host pool keyed
    # "snapshot". Previously only savevm was gated here, which left loadvm
    # and delvm to run ungated — 15+ concurrent loadvms starved the QEMU
    # monitor and caused telnet EOFs mid-savevm on other workers.
    require_snapshot_safe(agent, force=True)
    _maybe_quiesce_chrome(agent)
    _maybe_drain_microtasks(agent)
    _maybe_probe_timeticks(agent, "pre-savevm")
    _t_savevm = time.time()
    agent._snapshot_mgr.savevm(
        agent._snapshot_name,
        balloon_target_mb=get_balloon_target(agent),
        balloon_wait_s=12.0,
    )
    _savevm_elapsed = time.time() - _t_savevm
    logger.info(
        "GT-Rollout: savevm %s completed in %.2fs",
        agent._snapshot_name,
        _savevm_elapsed,
    )
    _validate_snapshot_after_save(
        agent,
        agent._snapshot_mgr,
        agent._snapshot_name,
    )
    agent._has_active_snapshot = True
    agent._last_savevm_mode = "sync"
    agent._last_savevm_actual_s = _savevm_elapsed
    agent._last_savevm_wait_s = time.time() - ensure_start

    # Diagnostic: verify guest MemTotal after balloon restore.
    # We saw cases where balloon reports 4096MB restored but guest
    # /proc/meminfo still shows ~2GB, causing swap thrashing.
    try:
        controller = getattr(agent, "_controller", None)
        if controller and hasattr(controller, "get_guest_memory_snapshot"):
            snap = controller.get_guest_memory_snapshot("post-savevm-balloon-restore")
            if snap:
                total = snap.get("mem_total_mb")
                avail = snap.get("mem_available_mb")
                swap = snap.get("swap_used_mb", 0)
                logger.info(
                    "Guest RAM after savevm+balloon restore: "
                    "MemTotal=%.0fMB, available=%.0fMB, swap_used=%.0fMB",
                    total or 0,
                    avail or 0,
                    swap or 0,
                )
    except Exception as e:
        logger.debug("Guest RAM probe after savevm failed: %s", e)


def _async_last_loadvm_enabled() -> bool:
    """Env gate for async last-candidate loadvm. Default ON. Set
    GT_ROLLOUT_ASYNC_LAST_LOADVM=0 to disable."""
    return os.environ.get("GT_ROLLOUT_ASYNC_LAST_LOADVM", "1") == "1"


def _parallel_qemu_screenshot_enabled(agent) -> bool:
    """Match the screenshot-provider gate used by the active candidate pool."""
    parallel_mgr = getattr(agent, "_parallel_mgr", None)
    if parallel_mgr is None:
        return False
    warm_pool = getattr(parallel_mgr, "_warm_pool", None)
    using_warm_pool = bool(
        warm_pool is not None and getattr(warm_pool, "is_warm", False)
    )
    env_name = (
        "GT_ROLLOUT_WARM_QEMU_SCREENSHOT"
        if using_warm_pool
        else "GT_ROLLOUT_QEMU_SCREENSHOT"
    )
    gate_enabled = os.environ.get(env_name, "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
    }
    if not gate_enabled:
        return False

    if using_warm_pool:
        qmp_ports = getattr(warm_pool, "_qmp_ports", None)
        if qmp_ports is None:
            qmp_ports = getattr(warm_pool, "qmp_ports", None)
        return bool(qmp_ports)

    # Cold candidates expose QMP only when the main QEMU command has an
    # external vmstate device. Internal-vmstate/HMP candidates use HTTP even
    # when the screenshot gate is on, so the restored main must do the same.
    detect_external = getattr(parallel_mgr, "_external_vmstate_device", None)
    extract_qemu = getattr(parallel_mgr, "_extract_qemu_cmdline", None)
    if callable(detect_external):
        base_args = getattr(parallel_mgr, "_base_qemu_args", None)
        if base_args is None and callable(extract_qemu):
            try:
                base_args = extract_qemu()
            except Exception as exc:
                logger.debug(
                    "GT-Rollout: candidate QMP capability probe failed: %s", exc
                )
                return False
        if base_args is not None:
            try:
                return detect_external(base_args) is not None
            except Exception as exc:
                logger.debug(
                    "GT-Rollout: external vmstate capability probe failed: %s", exc
                )
                return False

    # Lightweight test/dummy managers do not expose launch-capability helpers.
    return True


def _settle_restored_main_state0(agent, *, snapshot_mgr=None):
    """Wait for restored main UI to match candidate pre-action readiness."""
    # Serial rollout captures candidate State0 immediately; keep its restored
    # main path immediate too. The shared adaptive settle is parity work for
    # parallel candidate pools only.
    if not bool(getattr(agent, "_gt_rollout_parallel_active", False)):
        return None
    controller = getattr(agent, "_controller", None)
    if controller is None:
        return None
    controller_getter = getattr(controller, "get_screenshot_rollout", None)
    if not callable(controller_getter):
        controller_getter = getattr(controller, "get_screenshot", None)

    def controller_http_getter():
        http = getattr(controller, "_http", None)
        http_server = getattr(controller, "http_server", "")
        if http is None or not http_server:
            return controller_getter() if callable(controller_getter) else None
        try:
            response = http.get(
                http_server + "/screenshot",
                timeout=(2, 5),
                headers={"Connection": "close"},
            )
            if response.status_code == 200:
                return response.content
        except Exception as exc:
            logger.debug("GT-Rollout: restored-main HTTP screenshot failed: %s", exc)
        return None

    qemu_getter = getattr(snapshot_mgr, "screendump_png", None)
    if _parallel_qemu_screenshot_enabled(agent) and callable(qemu_getter):

        def screenshot_getter():
            try:
                frame = qemu_getter()
                if frame:
                    return frame
            except Exception as exc:
                logger.debug(
                    "GT-Rollout: restored-main QEMU screenshot failed; "
                    "falling back to controller: %s",
                    exc,
                )
            return controller_getter() if callable(controller_getter) else None

    else:
        # Candidate pools explicitly bypass QMP when their QEMU gate is off;
        # bypass controller QMP preferences here too so providers stay equal.
        screenshot_getter = controller_http_getter

    if not callable(screenshot_getter):
        return None

    try:
        # Lazy import keeps snapshot lifecycle independent from parallel-rollout
        # provider imports while reusing the exact candidate State0 settle loop.
        from mm_agents.gta1.gt_rollout.parallel.settle import capture_stable_state0

        timing = {}
        frame = capture_stable_state0(screenshot_getter, timing=timing)
        logger.info(
            "GT-Rollout: restored main State0 settled in %.2fs",
            float(timing.get("state0_settle_s", 0.0) or 0.0),
        )
        return frame
    except Exception as exc:
        logger.warning(
            "GT-Rollout: restored main State0 settle failed; continuing: %s",
            exc,
        )
        return None


def publish_restored_main_cursor(agent) -> None:
    """Replay the main pointer on clones so CSS hover state survives loadvm."""
    if not bool(getattr(agent, "_gt_rollout_parallel_active", False)):
        return
    parallel_mgr = getattr(agent, "_parallel_mgr", None)
    if parallel_mgr is None:
        return
    controller = getattr(agent, "_controller", None)
    http = getattr(controller, "_http", None)
    http_server = getattr(controller, "http_server", "")
    if http is None or not http_server:
        return
    try:
        response = http.get(http_server + "/cursor_position", timeout=(2, 3))
        if response.status_code != 200:
            return
        data = response.json()
        if not isinstance(data, (list, tuple)) or len(data) != 2:
            return
        position = (int(data[0]), int(data[1]))
    except Exception as exc:
        logger.debug("GT-Rollout: main cursor probe failed: %s", exc)
        return

    epoch = int(getattr(agent, "_state0_cursor_sync_epoch", 0) or 0) + 1
    agent._state0_cursor_sync_epoch = epoch
    agent._restored_main_cursor_position = position
    warm_pool = getattr(parallel_mgr, "_warm_pool", None)
    applied = getattr(parallel_mgr, "_state0_cursor_sync_applied", None)
    if not isinstance(applied, dict):
        applied = getattr(warm_pool, "_state0_cursor_sync_applied", None)
    if not isinstance(applied, dict):
        applied = {}
    targets = [parallel_mgr, warm_pool]
    for target in targets:
        if target is None:
            continue
        target._state0_cursor_position = position
        target._state0_cursor_sync_epoch = epoch
        # Cold rollout and warm-pool/horizon execution alternate ownership of
        # the same candidate VMs. Share the map so one owner cannot replay the
        # original State0 cursor after another owner already applied it.
        target._state0_cursor_sync_applied = applied
    logger.info(
        "GT-Rollout: restored main cursor published for candidate State0: "
        "position=%s epoch=%d",
        position,
        epoch,
    )


def normalize_restored_main_state0(agent, *, snapshot_mgr=None):
    """Recover, repair, then settle a restored main VM before capture/action."""
    resolved_snapshot_mgr = snapshot_mgr or agent._snapshot_mgr
    controller = getattr(agent, "_controller", None)
    if controller is not None and hasattr(controller, "close_connections"):
        controller.close_connections()
    wait_for_vm_recovery(
        agent,
        snapshot_mgr=resolved_snapshot_mgr,
        snapshot_name=agent._snapshot_name,
    )
    _maybe_kill_network_service(agent)
    frame = _settle_restored_main_state0(
        agent,
        snapshot_mgr=resolved_snapshot_mgr,
    )
    publish_restored_main_cursor(agent)
    return frame


def start_async_last_loadvm(agent, *, pause_after_restore: bool = False) -> None:
    """Spawn a background thread that runs loadvm + wait_for_vm_recovery.

    Called in place of the inline restore after the LAST candidate's
    screenshot in serial+cold mode, so the restore can overlap with the
    Judge LLM call. The caller must join via join_async_last_loadvm()
    before executing anything that assumes the VM is back at the snapshot.

    When ``pause_after_restore`` is true, load the snapshot and immediately
    pause the restored guest. Recovery is deferred until the join resumes the
    VM. This lets a warm-parallel restore overlap a potentially long Judge
    call without allowing guest timers or animations to advance meanwhile.
    """
    if agent._async_last_loadvm_thread is not None:
        logger.warning(
            "GT-Rollout: start_async_last_loadvm called with thread already in flight; skipping"
        )
        return

    snapshot_name = agent._snapshot_name
    snapshot_mgr = agent._snapshot_mgr
    agent._async_last_loadvm_pause_after_restore = bool(pause_after_restore)
    agent._async_last_loadvm_paused = False
    agent._async_last_loadvm_snapshot_mgr = snapshot_mgr

    def _worker():
        t0 = time.time()
        try:
            snapshot_mgr.loadvm(snapshot_name)
            if pause_after_restore:
                # QMP/HMP loadvm resumes the saved running state. Pause it as
                # soon as the load completes so a Judge retry cannot consume a
                # time-sensitive dialog while the main thread is blocked.
                snapshot_mgr.stop_vm()
                agent._async_last_loadvm_paused = True
            else:
                normalize_restored_main_state0(
                    agent,
                    snapshot_mgr=snapshot_mgr,
                )
        except BaseException as e:  # noqa: BLE001 - surface later on main thread
            agent._async_last_loadvm_error = e
            logger.warning("GT-Rollout: async last-loadvm failed in background: %s", e)
        finally:
            agent._async_last_loadvm_bg_elapsed = time.time() - t0

    thread = threading.Thread(
        target=_worker, name="gt-rollout-async-last-loadvm", daemon=True
    )
    agent._async_last_loadvm_thread = thread
    thread.start()


def join_async_last_loadvm(agent) -> float:
    """Join the async last-loadvm thread, re-raising any captured error.

    If the restore requested a post-load pause, resume and recover the guest
    before returning. Returns the critical-path wait duration, including that
    resume/recovery work (0.0 if no work was in flight).
    """
    thread = getattr(agent, "_async_last_loadvm_thread", None)
    pause_after_restore = bool(
        getattr(agent, "_async_last_loadvm_pause_after_restore", False)
    )
    if thread is None and not pause_after_restore:
        return 0.0
    t0 = time.time()
    if thread is not None:
        thread.join()
    agent._async_last_loadvm_thread = None
    async_error = getattr(agent, "_async_last_loadvm_error", None)
    resume_error = None
    if pause_after_restore:
        snapshot_mgr = (
            getattr(agent, "_async_last_loadvm_snapshot_mgr", None)
            or agent._snapshot_mgr
        )
        resumed = False
        # cont_vm is idempotent for QMP and safe after a partial stop_vm
        # failure. Always issue it for an owned pause request so exception
        # unwinding cannot leave the main VM frozen. Retry once because a
        # monitor reconnect can fail even when the first cont reached QEMU.
        for attempt in range(2):
            try:
                snapshot_mgr.cont_vm()
                resumed = True
                resume_error = None
                break
            except BaseException as e:  # noqa: BLE001 - surface below
                resume_error = e
                if attempt == 0:
                    logger.warning(
                        "GT-Rollout: main VM resume failed; retrying once: %s",
                        e,
                    )
        if resumed and async_error is None:
            try:
                normalize_restored_main_state0(
                    agent,
                    snapshot_mgr=snapshot_mgr,
                )
            except BaseException as e:  # noqa: BLE001 - surface below
                resume_error = e
        if resumed:
            agent._async_last_loadvm_pause_after_restore = False
            agent._async_last_loadvm_paused = False
            agent._async_last_loadvm_snapshot_mgr = None
    else:
        agent._async_last_loadvm_snapshot_mgr = None
    wait_s = time.time() - t0
    agent._async_last_loadvm_wait_s = wait_s
    if async_error is not None:
        agent._async_last_loadvm_error = None
        if resume_error is not None:
            logger.warning(
                "GT-Rollout: failed to resume main VM after async restore error: %s",
                resume_error,
            )
        raise async_error
    if resume_error is not None:
        raise resume_error
    return wait_s


def _warm_pool_task_reuse_enabled(agent) -> bool:
    manager = getattr(agent, "_parallel_mgr", None)
    return bool(
        env_flag("GT_ROLLOUT_WARM_POOL", False)
        and env_flag("GT_ROLLOUT_WARM_POOL_REUSE_TASKS", False)
        and manager is not None
        and getattr(manager, "warm_pool_enabled", False)
        and getattr(manager, "warm_pool_reuse_tasks", False)
        and not getattr(manager, "_warm_pool_invalidated", False)
    )


def _cleanup_parallel_manager(manager, *, retain_warm_pool: bool) -> None:
    """Call old manager shims compatibly without hiding implementation errors."""
    cleanup_all = manager.cleanup_all
    if not retain_warm_pool:
        cleanup_all()
        return

    try:
        parameters = inspect.signature(cleanup_all).parameters.values()
        accepts_retention = any(
            parameter.name == "retain_warm_pool"
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )
    except (TypeError, ValueError):
        # Unknown callable signature: fail closed if it rejects the keyword.
        accepts_retention = True
    if accepts_retention:
        cleanup_all(retain_warm_pool=True)
    else:
        cleanup_all()


def cleanup_snapshot_resources(agent, *, final: bool = False) -> None:
    """Delete active snapshot; retain only healthy opted-in pools per task."""
    cleanup_errors = []
    parallel_mgr = getattr(agent, "_parallel_mgr", None)
    try:
        discard_async_reference_state0(agent)
    except BaseException as e:  # noqa: BLE001 - teardown must continue
        if _is_shutdown_exception(e):
            if parallel_mgr is not None:
                setattr(parallel_mgr, "_warm_pool_invalidated", True)
            raise
        cleanup_errors.append(("async snapshot state", e))
        logger.warning("GT-Rollout: failed to discard async snapshot state: %s", e)

    if cleanup_errors and parallel_mgr is not None:
        # Async-state failure already means task-boundary reuse is unproven.
        setattr(parallel_mgr, "_warm_pool_invalidated", True)
    if parallel_mgr is not None:
        try:
            # Any earlier teardown error invalidates ownership. In particular,
            # a failed async State0 resume must never take the retention path.
            retain = (
                not final
                and not cleanup_errors
                and _warm_pool_task_reuse_enabled(agent)
            )
            _cleanup_parallel_manager(parallel_mgr, retain_warm_pool=retain)
        except BaseException as e:  # noqa: BLE001 - destroy before surfacing
            # Never let a failed task-boundary cleanup make the next task
            # eligible to rebind the old ownership. Keep the manager attached
            # so final worker cleanup can retry its teardown.
            setattr(parallel_mgr, "_warm_pool_invalidated", True)
            if _is_shutdown_exception(e):
                raise
            cleanup_errors.append(("parallel resources", e))
            logger.warning("GT-Rollout: parallel cleanup error: %s", e)
    if agent._has_active_snapshot and agent._snapshot_mgr:
        try:
            agent._snapshot_mgr.delvm(agent._snapshot_name)
            agent._has_active_snapshot = False
        except BaseException as e:  # noqa: BLE001 - continue all teardown
            if _is_shutdown_exception(e):
                if parallel_mgr is not None:
                    setattr(parallel_mgr, "_warm_pool_invalidated", True)
                raise
            cleanup_errors.append(("snapshot", e))
            logger.warning("GT-Rollout: failed to delete snapshot: %s", e)

    if cleanup_errors and parallel_mgr is not None:
        # A snapshot deletion failure must also destroy a pool that may have
        # been retained before this later cleanup step failed.
        setattr(parallel_mgr, "_warm_pool_invalidated", True)
        try:
            parallel_mgr.cleanup_all()
        except BaseException as e:  # noqa: BLE001 - report after all attempts
            cleanup_errors.append(("parallel resources after cleanup error", e))
            if _is_shutdown_exception(e):
                raise
            logger.warning("GT-Rollout: failed to destroy invalidated pool: %s", e)

    if cleanup_errors:
        details = "; ".join(f"{label}: {error}" for label, error in cleanup_errors)
        raise RuntimeError(
            f"GT-Rollout {'final ' if final else ''}cleanup failed: {details}"
        ) from cleanup_errors[0][1]
