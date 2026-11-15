"""Cold VM rollout orchestration for ParallelRolloutManager."""

from __future__ import annotations

import logging
import math
import os
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Tuple

from .shared import (
    add_parallel_timing,
    env_flag,
    make_candidate_timing,
    make_parallel_manager_timing,
    reset_state0_cursor_replay,
)
from .process_ownership import REAP_HOST_TIMEOUT_S, build_rollout_vm_reap_script
from .host import rollout_port_launch_lock
from .vmstate import delete_candidate_vmstate_copy


logger = logging.getLogger("desktopenv.agent")
_REPAIR_SUCCESS_STATUSES = {"ok", "no_netsvc"}


def _resume_main_vm_with_retry(main_snapshot_mgr, manager_timing, label: str) -> None:
    """Resume the owner VM with one bounded retry; fail closed on both errors."""
    last_error = None
    for attempt in range(2):
        try:
            t_phase = time.time()
            main_snapshot_mgr._send_command("cont")
            add_parallel_timing(
                manager_timing,
                "parallel_resume_main_s",
                time.time() - t_phase,
            )
            return
        except Exception as exc:
            last_error = exc
            logger.warning(
                "Parallel rollout: main VM resume failed for %s (attempt %d/2): %s",
                label,
                attempt + 1,
                exc,
            )
    raise RuntimeError(
        f"Parallel rollout: failed to resume main VM after retry ({label})"
    ) from last_error


def _fail_closed_after_main_resume_failure(
    self, resume_error: BaseException, label: str
):
    """Destroy candidate ownership before surfacing a failed main resume."""
    self._warm_pool_invalidated = True
    try:
        # cleanup_all() destroys a registered warm pool and also reaps any
        # still-local rollout processes/overlays. It retains manager ownership
        # if host-specific teardown cannot be confirmed.
        self.cleanup_all()
    except Exception as cleanup_error:
        raise RuntimeError(
            "Parallel rollout: main VM resume failed and candidate ownership "
            f"could not be destroyed ({label})"
        ) from cleanup_error
    if isinstance(resume_error, (KeyboardInterrupt, SystemExit)) or (
        resume_error.__class__.__name__ == "WorkerShutdown"
    ):
        raise resume_error
    raise RuntimeError(
        "Parallel rollout: main VM resume failed; candidate ownership was "
        f"destroyed and rollout is invalid ({label})"
    ) from resume_error


def _resume_main_vm_or_fail_closed(self, main_snapshot_mgr, manager_timing, label: str):
    """Resume the main VM or destroy candidate ownership before re-raising."""
    try:
        _resume_main_vm_with_retry(main_snapshot_mgr, manager_timing, label)
    except BaseException as exc:
        logger.error("Parallel rollout: failed to resume main VM: %s", exc)
        _fail_closed_after_main_resume_failure(self, exc, label)


def _qga_client_cls():
    from scripts.python.qemu import QGAGuestAgent

    return QGAGuestAgent


def _kill_chrome_network_service(*args, **kwargs):
    from desktop_env.controllers.browser_loading import kill_chrome_network_service

    return kill_chrome_network_service(*args, **kwargs)


def _qga_allowed_for_current_mode() -> bool:
    from desktop_env.qga_policy import qga_allowed_for_current_mode

    return qga_allowed_for_current_mode()


def _effective_qga_policy(self) -> Tuple[bool, bool]:
    """Return (enabled, strict) for this rollout's Chrome repair transport."""
    requested = bool(getattr(self, "_parallel_qga_requested", lambda: False)())
    enabled = requested and _qga_allowed_for_current_mode()
    strict = enabled and (
        bool(getattr(self, "_parallel_qga_strict", lambda: False)())
        or env_flag("OSWORLD_QGA_STRICT", False)
    )
    return enabled, strict


def _repair_attempts() -> int:
    try:
        value = int(os.environ.get("GT_ROLLOUT_CHROME_NETSVC_RETRIES", "2"))
    except (TypeError, ValueError):
        value = 2
    return min(3, max(1, value))


def _repair_retry_delay_s() -> float:
    try:
        value = float(os.environ.get("GT_ROLLOUT_CHROME_NETSVC_RETRY_DELAY_S", "0.1"))
    except (TypeError, ValueError):
        value = 0.1
    if not math.isfinite(value):
        value = 0.1
    return min(0.25, max(0.0, value))


def _repair_deadline_s() -> float:
    try:
        value = float(os.environ.get("GT_ROLLOUT_CHROME_NETSVC_DEADLINE_S", "8.0"))
    except (TypeError, ValueError):
        value = 8.0
    if not math.isfinite(value):
        value = 8.0
    return min(30.0, max(0.5, value))


def _repair_result(
    *,
    ok: bool,
    status: str,
    attempts: int,
    started: float,
    error: Optional[str] = None,
) -> Dict:
    result = {
        "ok": bool(ok),
        "status": status,
        "attempts": int(attempts),
        "elapsed_s": round(max(0.0, time.monotonic() - started), 3),
    }
    if error:
        result["error"] = error
    return result


def _repair_loaded_candidate(
    self,
    idx: int,
    snapshot_loaded: bool = True,
    *,
    qmp_restored: bool = False,
) -> Dict:
    """Refresh restored Chrome networking before candidate action execution."""
    started = time.monotonic()
    if not snapshot_loaded:
        return _repair_result(
            ok=True,
            status="not_restored",
            attempts=0,
            started=started,
        )
    if not env_flag("GT_ROLLOUT_CHROME_NETSVC_KILL", True):
        return _repair_result(
            ok=True,
            status="disabled",
            attempts=0,
            started=started,
        )

    try:
        server_port, _monitor_port = self._port_pairs[idx]
    except Exception as exc:
        logger.warning("Cold VM %d: candidate endpoint unavailable: %s", idx, exc)
        return _repair_result(
            ok=False,
            status="endpoint_error",
            attempts=0,
            started=started,
            error=repr(exc),
        )

    # Internal QEMU ``-loadvm`` restores stale guest-agent state.  Its
    # snapshot-loaded candidates must use HTTP repair directly.  External
    # QMP restores keep the effective strict-QGA policy.
    if qmp_restored:
        qga_enabled, qga_strict = _effective_qga_policy(self)
    else:
        qga_enabled, qga_strict = False, False
    qga_ports = getattr(self, "_qga_ports", [])
    qga_port = qga_ports[idx] if idx < len(qga_ports) else None
    attempts = _repair_attempts()
    retry_delay_s = _repair_retry_delay_s()
    deadline_at = started + _repair_deadline_s()
    last_status = "not_attempted"
    last_error = None
    attempts_used = 0

    for attempt in range(1, attempts + 1):
        remaining_s = deadline_at - time.monotonic()
        if remaining_s <= 0.05:
            last_status = "deadline_exceeded"
            break
        attempts_used = attempt
        qga = None
        result = None
        try:
            if qga_enabled and qga_port:
                try:
                    qga = _qga_client_cls()(
                        host="localhost",
                        port=int(qga_port),
                        ssh_host=getattr(self, "ssh_host", None),
                        timeout=min(5.0, max(0.05, remaining_s)),
                    )
                    qga.connect()
                except Exception as exc:
                    last_error = repr(exc)
                    if qga is not None:
                        try:
                            qga.close()
                        except Exception:
                            pass
                    qga = None
                    if qga_strict:
                        result = {
                            "status": "qga_error",
                            "error": last_error,
                        }

            if result is None and qga_enabled and qga_strict and not qga_port:
                result = {
                    "status": "qga_unavailable",
                    "error": "no candidate QGA endpoint",
                }

            if result is None:
                result = _kill_chrome_network_service(
                    getattr(self, "ssh_host", None) or "localhost",
                    server_port,
                    wait_respawn_s=min(2.5, max(0.05, remaining_s)),
                    qga_client=qga,
                    qga_first=qga_enabled,
                    qga_strict=qga_strict,
                    transport_timeout_s=remaining_s,
                )
        except Exception as exc:
            last_status = "exception"
            last_error = repr(exc)
            result = {"status": last_status, "error": last_error}
        finally:
            if qga is not None:
                try:
                    qga.close()
                except Exception:
                    pass

        status = result.get("status") if isinstance(result, dict) else None
        if status in _REPAIR_SUCCESS_STATUSES:
            logger.info(
                "Cold VM %d: post-load Chrome network repaired (netsvc=%s attempt=%d)",
                idx,
                status,
                attempt,
            )
            return _repair_result(
                ok=True,
                status=status,
                attempts=attempt,
                started=started,
            )

        last_status = status or "invalid_response"
        if isinstance(result, dict):
            last_error = result.get("error") or last_error
        if time.monotonic() >= deadline_at:
            last_status = "deadline_exceeded"
            break
        if attempt < attempts and retry_delay_s:
            sleep_s = min(
                retry_delay_s,
                max(0.0, deadline_at - time.monotonic()),
            )
            if sleep_s:
                time.sleep(sleep_s)

    logger.warning(
        "Cold VM %d: post-load Chrome network repair incomplete "
        "(status=%s attempts=%d)%s",
        idx,
        last_status,
        attempts_used,
        f": {last_error}" if last_error else "",
    )
    return _repair_result(
        ok=False,
        status=last_status,
        attempts=attempts_used,
        started=started,
        error=last_error,
    )


def _repair_loaded_candidates(
    self,
    snapshot_loaded: List[bool],
    *,
    qmp_restored: bool = False,
) -> List[Dict]:
    """Repair every snapshot-restored candidate before any action is captured."""
    results = [
        _repair_result(
            ok=True,
            status="not_restored",
            attempts=0,
            started=time.monotonic(),
        )
        for _loaded in snapshot_loaded
    ]
    indices = [idx for idx, loaded in enumerate(snapshot_loaded) if loaded]
    if not indices:
        return results

    def _repair_one(idx: int) -> Dict:
        try:
            return _repair_loaded_candidate(
                self,
                idx,
                snapshot_loaded[idx],
                qmp_restored=qmp_restored,
            )
        except Exception as exc:
            logger.warning("Cold VM %d: repair worker failed: %s", idx, exc)
            return {
                "ok": False,
                "status": "worker_error",
                "attempts": 0,
                "elapsed_s": 0.0,
                "error": repr(exc),
            }

    with ThreadPoolExecutor(max_workers=len(indices)) as executor:
        for idx, result in zip(indices, executor.map(_repair_one, indices)):
            results[idx] = result
    return results


def _repair_succeeded(result) -> bool:
    if isinstance(result, bool):
        return result
    return isinstance(result, dict) and bool(result.get("ok"))


def _repair_failure_timing(result: Dict) -> Dict:
    timing = make_candidate_timing(skipped=True)
    timing.update(
        {
            "repair_failed": True,
            "repair_status": result.get("status", "unknown"),
            "repair_attempts": result.get("attempts", 0),
            "repair_s": result.get("elapsed_s", 0.0),
        }
    )
    return timing


def _repair_timing_fields(result: Dict, *, failed: bool = False) -> Dict:
    return {
        "repair_failed": bool(failed),
        "repair_status": result.get("status", "unknown"),
        "repair_attempts": result.get("attempts", 0),
        "repair_s": result.get("elapsed_s", 0.0),
    }


def _execution_failure_timing(exc: Exception) -> Dict:
    timing = make_candidate_timing(skipped=True)
    timing.update(
        {
            "execution_failed": True,
            "execution_error": repr(exc),
        }
    )
    return timing


def _prepare_cold_rollout(
    self,
    k: int,
    main_snapshot_mgr,
    manager_timing: Dict,
    t0: float,
    generation: Dict,
) -> None:
    """Prepare the paused main VM, overlays, and per-candidate vmstates."""
    t_phase = time.time()
    if self._base_qemu_args is None:
        self._base_qemu_args = self._extract_qemu_cmdline()
        self._disk_arg, self._disk_path, self._pflash_paths = (
            self._identify_disk_files(self._base_qemu_args)
        )
        logger.info(
            "Parallel rollout: disk_arg=%s disk=%s pflash=%s",
            self._disk_arg,
            self._disk_path,
            self._pflash_paths,
        )
    add_parallel_timing(
        manager_timing,
        "parallel_qemu_cmd_s",
        time.time() - t_phase,
    )

    t_phase = time.time()
    main_snapshot_mgr._send_command("stop")
    add_parallel_timing(
        manager_timing,
        "parallel_pause_main_s",
        time.time() - t_phase,
    )
    logger.info("Parallel rollout: main VM paused")

    use_qmp_load = self._external_vmstate_device(self._base_qemu_args) is not None
    has_qga = self._has_qga_chardev(self._base_qemu_args)
    # External vmstate load is topology-sensitive. Preserve the QGA
    # chardev/device with a rewritten port even when action execution is
    # not using QGA.
    use_qga = has_qga and (self._parallel_qga_requested() or use_qmp_load)
    generation.update(
        {
            "use_qmp_load": use_qmp_load,
            "use_qga": use_qga,
            "ports_per_vm": 2 + (1 if use_qmp_load else 0) + (1 if use_qga else 0),
        }
    )

    t_phase = time.time()
    overlay_disks, overlay_pflash_sets = self._create_overlays(k)
    generation["overlay_disks"] = overlay_disks
    generation["overlay_pflash_sets"] = overlay_pflash_sets
    self._overlay_disks = overlay_disks
    add_parallel_timing(
        manager_timing,
        "parallel_overlay_s",
        time.time() - t_phase,
    )
    logger.info(
        "Parallel rollout: created %d overlay sets in %.1fs",
        k,
        time.time() - t0,
    )

    # Pre-warm page cache (Option 2): read overlay files into OS page cache
    # so cold loadvm hits RAM instead of SSD. Disabled by default.
    if self.prewarm_page_cache:
        t_phase = time.time()
        self._prewarm_page_cache(overlay_disks, overlay_pflash_sets)
        add_parallel_timing(
            manager_timing,
            "parallel_prewarm_s",
            time.time() - t_phase,
        )

    if use_qmp_load:
        generation["vmstate_loads_detached"] = False
        t_phase = time.time()
        candidate_vmstates = self._prepare_candidate_vmstate_copies(k)
        generation["candidate_vmstates"] = candidate_vmstates
        self._validate_candidate_vmstate_paths(
            candidate_vmstates,
            k,
            log_label="Parallel rollout",
        )
        add_parallel_timing(
            manager_timing,
            "parallel_vmstate_copy_s",
            time.time() - t_phase,
        )


def _launch_cold_rollout_vms(
    self,
    k: int,
    manager_timing: Dict,
    t0: float,
    generation: Dict,
) -> None:
    """Allocate ports and launch the candidate VMs for one generation."""
    overlay_disks = generation["overlay_disks"]
    overlay_pflash_sets = generation["overlay_pflash_sets"]
    candidate_vmstates = generation["candidate_vmstates"]
    snapshot_loaded = generation["snapshot_loaded"]
    use_qmp_load = generation["use_qmp_load"]
    use_qga = generation["use_qga"]
    ports_per_vm = generation["ports_per_vm"]

    port_launch_lock = rollout_port_launch_lock(self.ssh_host)
    lock_started = time.time()
    port_launch_lock.acquire()
    lock_wait_s = time.time() - lock_started
    if lock_wait_s > 0.05:
        logger.info(
            "Parallel rollout: port launch lock acquired in %.2fs for host=%s",
            lock_wait_s,
            self.ssh_host or "local",
        )
    try:
        t_phase = time.time()
        all_ports = self._find_free_ports(k * ports_per_vm)
    except BaseException:
        port_launch_lock.release()
        raise
    add_parallel_timing(
        manager_timing,
        "parallel_port_alloc_s",
        time.time() - t_phase,
    )
    port_pairs = [(all_ports[i], all_ports[k + i]) for i in range(k)]
    qmp_ports = all_ports[k * 2 : k * 3] if use_qmp_load else []
    qga_start = k * (3 if use_qmp_load else 2)
    qga_ports = all_ports[qga_start : qga_start + k] if use_qga else []
    self._port_pairs = port_pairs
    self._qga_ports = qga_ports
    self._qmp_ports = qmp_ports
    generation.update(
        {
            "port_pairs": port_pairs,
            "qmp_ports": qmp_ports,
            "qga_ports": qga_ports,
        }
    )

    def _rollout_listener_ports(idx: int) -> list[int]:
        listener_ports: list[int] = []
        if idx < len(port_pairs):
            listener_ports.extend(port_pairs[idx])
        if idx < len(qmp_ports):
            listener_ports.append(qmp_ports[idx])
        if idx < len(qga_ports):
            listener_ports.append(qga_ports[idx])
        return listener_ports

    def _rollout_owned_paths(idx: int) -> set[str]:
        owned_paths = {overlay_disks[idx]} if idx < len(overlay_disks) else set()
        if idx < len(overlay_pflash_sets):
            owned_paths.update(overlay_pflash_sets[idx])
        return owned_paths

    def _reap_rollout_artifacts(idx: int) -> None:
        """Reap exact artifacts when launch returned no usable PID."""
        owned_paths = _rollout_owned_paths(idx)
        if not owned_paths:
            return
        self._run_on_host(
            build_rollout_vm_reap_script(
                [],
                owned_paths,
                _rollout_listener_ports(idx),
            ),
            timeout=REAP_HOST_TIMEOUT_S,
        )

    def _terminate_rollout_pid(idx: int) -> None:
        if idx >= len(self._rollout_pids):
            return
        pid = str(self._rollout_pids[idx] or "").strip()
        if not pid:
            _reap_rollout_artifacts(idx)
            return
        owned_paths = _rollout_owned_paths(idx)
        self._run_on_host(
            build_rollout_vm_reap_script(
                [pid],
                owned_paths,
                _rollout_listener_ports(idx),
                pid_identities=self._overlay_registry.pid_identities(owned_paths),
            ),
            timeout=REAP_HOST_TIMEOUT_S,
        )

    generation["terminate_rollout_pid"] = _terminate_rollout_pid

    def _publish_rollout_pid_and_bind(idx: int, pid: str) -> str:
        """Keep the slot visible before binding exact artifact ownership."""
        pid_text = str(pid).strip()
        if not pid_text:
            raise RuntimeError(f"Parallel rollout: VM {idx} returned no PID")
        while len(self._rollout_pids) <= idx:
            self._rollout_pids.append("")
        self._rollout_pids[idx] = pid_text
        try:
            self._overlay_registry.bind_pid(overlay_disks[idx], pid_text)
            for overlay_path in overlay_pflash_sets[idx]:
                self._overlay_registry.bind_pid(overlay_path, pid_text)
        finally:
            # A registry callback may raise or interrupt; never lose the slot
            # that lets cleanup use the candidate PID or artifact scan.
            self._rollout_pids[idx] = pid_text
        return pid_text

    def _launch_rollout_vm(idx: int) -> str:
        server_port, monitor_port = port_pairs[idx]
        qmp_port = qmp_ports[idx] if idx < len(qmp_ports) else None
        qga_port = qga_ports[idx] if idx < len(qga_ports) else None
        cmd_args = self._build_rollout_cmd(
            self._base_qemu_args,
            overlay_disks[idx],
            overlay_pflash_sets[idx],
            server_port,
            monitor_port,
            qga_port=qga_port,
            qmp_port=qmp_port,
            vmstate_path=(
                candidate_vmstates[idx] if idx < len(candidate_vmstates) else None
            ),
        )
        snapshot_loaded[idx] = "-loadvm" in cmd_args
        bind_paths = self._collect_bind_paths(cmd_args)
        inner_cmd = " ".join(shlex.quote(a) for a in cmd_args)
        apptainer_cmd = self._apptainer_exec_cmd(inner_cmd, bind_paths)
        pid = None
        try:
            # The production helper publishes its PID before returning. This
            # fallback also covers monkeypatched launch helpers and binds
            # ownership after the slot is already discoverable.
            pid = self._launch_vm(idx, apptainer_cmd, server_port, monitor_port)
            pid_text = _publish_rollout_pid_and_bind(idx, pid)
            logger.info(
                "Parallel rollout: VM %d ports server=%d monitor=%d qmp=%s qga=%s",
                idx,
                server_port,
                monitor_port,
                qmp_port,
                qga_port,
            )
            return pid_text
        except BaseException:
            # A wrapper can interrupt after the production helper has
            # published its PID, so finish the idempotent cold-side fallback
            # from the slot. If no PID was published, scan exact artifacts:
            # remote launch may have spawned before losing its connection.
            visible_pid = (
                str(self._rollout_pids[idx] or "").strip()
                if idx < len(self._rollout_pids)
                else ""
            )
            if pid is not None:
                # The cold publish path already made the slot durable before a
                # registry callback could interrupt.
                raise
            if visible_pid:
                try:
                    _publish_rollout_pid_and_bind(idx, visible_pid)
                except BaseException as bind_error:
                    logger.error(
                        "Parallel rollout: failed to bind VM %d after PID "
                        "publication: %s",
                        idx,
                        bind_error,
                    )
            else:
                try:
                    _reap_rollout_artifacts(idx)
                except BaseException as reap_error:
                    logger.error(
                        "Parallel rollout: artifact fallback failed for VM %d "
                        "after launch interruption: %s",
                        idx,
                        reap_error,
                    )
            raise

    relaunch_lock = threading.Lock()

    def _relaunch_rollout_vm(idx: int) -> int:
        with relaunch_lock:
            _terminate_rollout_pid(idx)
            with rollout_port_launch_lock(self.ssh_host):
                fresh_ports = self._find_free_ports(ports_per_vm)
                port_pairs[idx] = (fresh_ports[0], fresh_ports[1])
                if use_qmp_load:
                    qmp_ports[idx] = fresh_ports[2]
                if use_qga:
                    qga_ports[idx] = fresh_ports[3 if use_qmp_load else 2]
                pid = _launch_rollout_vm(idx)
                listener_ports = [*port_pairs[idx]]
                if idx < len(qmp_ports):
                    listener_ports.append(qmp_ports[idx])
                if idx < len(qga_ports):
                    listener_ports.append(qga_ports[idx])
                self._wait_for_rollout_vm_ports(pid, listener_ports)
                return qmp_ports[idx]

    generation["relaunch_rollout_vm"] = _relaunch_rollout_vm

    t_phase = time.time()
    try:
        # Keep slots present before launch so _launch_vm can publish each PID
        # immediately after the host returns it.
        self._rollout_pids = [""] * k
        for i in range(k):
            _launch_rollout_vm(i)
        for i, pid in enumerate(self._rollout_pids):
            listener_ports = [*port_pairs[i]]
            if i < len(qmp_ports):
                listener_ports.append(qmp_ports[i])
            if i < len(qga_ports):
                listener_ports.append(qga_ports[i])
            self._wait_for_rollout_vm_ports(pid, listener_ports)
    finally:
        port_launch_lock.release()
    add_parallel_timing(
        manager_timing,
        "parallel_vm_launch_s",
        time.time() - t_phase,
    )

    logger.info(
        "Parallel rollout: all %d VMs launched in %.1fs",
        k,
        time.time() - t0,
    )


def _load_cold_rollout_vmstates(
    self,
    manager_timing: Dict,
    generation: Dict,
) -> None:
    """Load the saved snapshot on QMP candidates, retrying safely."""
    qmp_ports = generation["qmp_ports"]
    if not qmp_ports:
        return

    candidate_vmstates = generation["candidate_vmstates"]
    snapshot_loaded = generation["snapshot_loaded"]
    relaunch_rollout_vm = generation["relaunch_rollout_vm"]
    t_load = time.time()

    def _load_with_retry(idx: int, qmp_port: int) -> None:
        vmstate_path = (
            candidate_vmstates[idx] if idx < len(candidate_vmstates) else None
        )
        try:
            self._load_snapshot_on_rollout_vm(
                idx,
                qmp_port,
                vmstate_path=vmstate_path,
            )
            snapshot_loaded[idx] = True
        except Exception:
            if not self._serialize_vmstate_loads():
                self._force_serial_vmstate_load = True
                logger.warning(
                    "Parallel rollout VM %d concurrent QMP load failed; retrying "
                    "serialized and using serialized vmstate loads for this worker",
                    idx,
                )
                try:
                    self._load_snapshot_on_rollout_vm(
                        idx,
                        qmp_port,
                        serialize=True,
                        vmstate_path=vmstate_path,
                    )
                    snapshot_loaded[idx] = True
                    return
                except Exception:
                    logger.warning(
                        "Parallel rollout VM %d serialized QMP load retry failed; "
                        "relaunching VM with fresh ports",
                        idx,
                        exc_info=True,
                    )
            else:
                logger.warning(
                    "Parallel rollout VM %d QMP load failed; relaunching VM with "
                    "fresh ports",
                    idx,
                    exc_info=True,
                )
            fresh_qmp_port = relaunch_rollout_vm(idx)
            self._load_snapshot_on_rollout_vm(
                idx,
                fresh_qmp_port,
                serialize=True,
                vmstate_path=vmstate_path,
            )
            snapshot_loaded[idx] = True

    def _load_and_free_copy(idx: int, qmp_port: int) -> None:
        _load_with_retry(idx, qmp_port)
        # A successful load returns only after the vmstate blockdev detach is
        # verified, so the copy is unreferenced; keep it on failure for the
        # retry/relaunch paths above.
        if idx < len(candidate_vmstates):
            delete_candidate_vmstate_copy(self, candidate_vmstates[idx])

    with ThreadPoolExecutor(max_workers=len(qmp_ports)) as executor:
        futures = {
            executor.submit(_load_and_free_copy, i, qmp_port): i
            for i, qmp_port in enumerate(qmp_ports)
        }
        for future in as_completed(futures):
            future.result()
    generation["vmstate_loads_detached"] = True
    logger.info(
        "Parallel rollout: QMP snapshot-load completed on %d VMs in %.1fs",
        len(qmp_ports),
        time.time() - t_load,
    )
    add_parallel_timing(manager_timing, "loadvm_s", time.time() - t_load)


def _repair_and_execute_cold_rollout(
    self,
    actions: List[Dict],
    manager_timing: Dict,
    t0: float,
    generation: Dict,
) -> Tuple[
    List[Tuple[Optional[bytes], Optional[bytes], Dict]],
    List[Dict],
    List[bool],
    set,
]:
    """Repair restored guests, execute actions, and collect screenshots."""
    snapshot_loaded = generation["snapshot_loaded"]
    use_qmp_load = generation["use_qmp_load"]
    port_pairs = generation["port_pairs"]
    qga_ports = generation["qga_ports"]
    qmp_ports = generation["qmp_ports"]
    k = len(actions)

    t_repair = time.time()
    candidate_repair_results = _repair_loaded_candidates(
        self,
        snapshot_loaded,
        qmp_restored=use_qmp_load,
    )
    add_parallel_timing(
        manager_timing,
        "parallel_post_load_repair_s",
        time.time() - t_repair,
    )
    candidate_repair_ok = [
        _repair_succeeded(result) for result in candidate_repair_results
    ]
    failed_repair_indices = {
        idx
        for idx, loaded in enumerate(snapshot_loaded)
        if loaded and not candidate_repair_ok[idx]
    }
    self._candidate_repair_failed = [not ok for ok in candidate_repair_ok]
    if failed_repair_indices:
        logger.warning(
            "Parallel rollout: post-load Chrome repair failed for candidates %s",
            sorted(failed_repair_indices),
        )

    http_host = self.ssh_host or "localhost"
    results: List[Tuple[Optional[bytes], Optional[bytes], Dict]] = [
        (None, None, make_candidate_timing(skipped=True)) for _ in range(k)
    ]
    for idx, repair_result in enumerate(candidate_repair_results):
        if not candidate_repair_ok[idx]:
            results[idx] = (
                None,
                None,
                _repair_failure_timing(repair_result),
            )

    t_phase = time.time()
    with ThreadPoolExecutor(max_workers=k) as executor:
        futures = {}
        for i in range(k):
            if not candidate_repair_ok[i]:
                logger.warning(
                    "Parallel rollout: skipping VM %d action after failed "
                    "post-load Chrome network repair",
                    i,
                )
                continue
            base_url = f"http://{http_host}:{port_pairs[i][0]}"
            action_code = actions[i].get("action", "")
            is_app_launch = bool(actions[i].get("is_app_launch", False))
            execute_kwargs = {
                "qga_port": qga_ports[i] if i < len(qga_ports) else None,
                "qmp_port": qmp_ports[i] if i < len(qmp_ports) else None,
            }
            if is_app_launch:
                execute_kwargs["is_app_launch"] = True
            future = executor.submit(
                self._execute_on_rollout_vm,
                i,
                base_url,
                action_code,
                **execute_kwargs,
            )
            futures[future] = i
        for future in as_completed(futures):
            idx = futures[future]
            try:
                capture = future.result()
                if len(capture) > 2 and isinstance(capture[2], dict):
                    timing = dict(capture[2])
                else:
                    timing = make_candidate_timing(skipped=False)
                timing.update(
                    _repair_timing_fields(
                        candidate_repair_results[idx],
                        failed=False,
                    )
                )
                results[idx] = (capture[0], capture[1], timing)
            except Exception as e:
                logger.error("Parallel rollout: VM %d exception: %s", idx, e)
                self._candidate_execution_failed[idx] = True
                results[idx] = (None, None, _execution_failure_timing(e))
    add_parallel_timing(
        manager_timing,
        "parallel_candidate_workers_s",
        time.time() - t_phase,
    )

    total_time = time.time() - t0
    success_count = sum(1 for _, post, _ in results if post is not None)
    logger.info(
        "Parallel rollout: %d/%d screenshots captured in %.1fs",
        success_count,
        k,
        total_time,
    )
    return results, candidate_repair_results, candidate_repair_ok, failed_repair_indices


def rollout(
    self,
    actions: List[Dict],
    main_snapshot_mgr,
    defer_cleanup: bool = False,
) -> List[Tuple[Optional[bytes], Optional[bytes], Dict]]:
    """Execute k actions in parallel on k ephemeral VMs.

    Assumes savevm has already been called on the main VM (or chained source).
    Returns a list of ``(state0_screenshot, state1_screenshot, timing)`` tuples.

    If defer_cleanup=True, rollout VMs and overlays are NOT cleaned up.
    The caller must call chain_from_best() or cleanup_step() afterward.

    When warm_pool_enabled=True and the pool is warm, uses disk swap + loadvm
    instead of full VM launch (~5s vs ~28s).
    """
    k = len(actions)
    self._candidate_repair_failed = [False] * k
    self._candidate_execution_failed = [False] * k
    self._force_serial_vmstate_load = False
    if k == 0:
        return []

    # Warm pool path: swap disks + loadvm on existing VMs
    if self.warm_pool_enabled and self._warm_pool and self._warm_pool.is_warm:
        return self._rollout_warm(actions, main_snapshot_mgr)

    # Every cold rollout launches new VM instances. Even when the main cursor
    # probe transiently fails to advance its epoch, these clones still require
    # one replay after loadvm.
    reset_state0_cursor_replay(self)

    t0 = time.time()
    manager_timing = make_parallel_manager_timing()
    self._last_rollout_manager_timing = manager_timing
    generation = {
        "candidate_vmstates": [],
        "snapshot_loaded": [False] * k,
        "overlay_disks": [],
        "overlay_pflash_sets": [],
        "port_pairs": [],
        "qmp_ports": [],
        "qga_ports": [],
        "use_qmp_load": False,
        "use_qga": False,
        "ports_per_vm": 0,
        "vmstate_loads_detached": True,
        "terminate_rollout_pid": None,
        "relaunch_rollout_vm": None,
    }
    candidate_repair_results: List[Dict] = []
    candidate_repair_ok = [True] * k
    failed_repair_indices = set()
    candidate_failure_indices = set()
    all_candidate_failed = False

    try:
        _prepare_cold_rollout(
            self,
            k,
            main_snapshot_mgr,
            manager_timing,
            t0,
            generation,
        )

        _launch_cold_rollout_vms(self, k, manager_timing, t0, generation)

        _load_cold_rollout_vmstates(self, manager_timing, generation)
        (
            results,
            candidate_repair_results,
            candidate_repair_ok,
            failed_repair_indices,
        ) = _repair_and_execute_cold_rollout(
            self,
            actions,
            manager_timing,
            t0,
            generation,
        )
        return results

    finally:
        t_cleanup = time.time()
        candidate_vmstates = generation["candidate_vmstates"]
        vmstate_loads_detached = generation["vmstate_loads_detached"]
        terminate_rollout_pid = generation["terminate_rollout_pid"]
        failed_execution_indices = {
            idx
            for idx, failed in enumerate(
                getattr(self, "_candidate_execution_failed", []) or []
            )
            if failed
        }
        candidate_failure_indices = failed_repair_indices | failed_execution_indices
        all_candidate_failed = (
            bool(candidate_failure_indices) and len(candidate_failure_indices) == k
        )
        forced_vm_cleanup = bool(candidate_vmstates and not vmstate_loads_detached)
        if forced_vm_cleanup:
            logger.error(
                "Parallel rollout: vmstate detach was not confirmed; "
                "killing candidate VMs before deleting their vmstate generation"
            )
            self._kill_rollout_vms()
        if candidate_failure_indices and defer_cleanup and not all_candidate_failed:
            for idx in sorted(candidate_failure_indices):
                try:
                    if terminate_rollout_pid is not None:
                        terminate_rollout_pid(idx)
                    if idx < len(self._rollout_pids):
                        self._rollout_pids[idx] = ""
                except Exception as exc:
                    logger.error(
                        "Parallel rollout: failed to reap repaired candidate VM %d: %s",
                        idx,
                        exc,
                    )
        if all_candidate_failed:
            # No candidate can be judged or chained. Destroy the whole
            # generation before returning so the caller cannot retain it.
            self._kill_rollout_vms()
        self._cleanup_candidate_vmstate_copies(candidate_vmstates)
        if self.warm_pool_enabled and not defer_cleanup:
            # Warm pool: register VMs instead of killing them
            warm_pool_registered = (
                False
                if forced_vm_cleanup or candidate_failure_indices
                else self._register_warm_pool()
            )
            _resume_main_vm_or_fail_closed(
                self,
                main_snapshot_mgr,
                manager_timing,
                "warm-pool registration",
            )
            logger.info(
                "Parallel rollout: main VM resumed (%s)",
                "warm pool active" if warm_pool_registered else "cold cleanup fallback",
            )
            if not warm_pool_registered:
                self._kill_rollout_vms()
                self._cleanup_overlays()
        elif defer_cleanup:
            # Caller will handle cleanup via chain_from_best() or cleanup_step()
            # Just resume main VM
            _resume_main_vm_or_fail_closed(
                self,
                main_snapshot_mgr,
                manager_timing,
                "cleanup deferred",
            )
            logger.info("Parallel rollout: main VM resumed (cleanup deferred)")
            if forced_vm_cleanup or all_candidate_failed:
                self._cleanup_overlays()
        else:
            # Default: kill rollout VMs, resume main VM, clean up overlays
            self._kill_rollout_vms()
            _resume_main_vm_or_fail_closed(
                self,
                main_snapshot_mgr,
                manager_timing,
                "default cleanup",
            )
            logger.info("Parallel rollout: main VM resumed")
            self._cleanup_overlays()
        add_parallel_timing(
            manager_timing,
            "parallel_cleanup_s",
            time.time() - t_cleanup,
        )
