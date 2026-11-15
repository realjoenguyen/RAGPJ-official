"""VM launch and candidate execution helpers for parallel GT-rollout."""

from __future__ import annotations

import hashlib
import logging
import os
import shlex
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, Optional, Tuple

import requests

from scripts.python.qemu import QGAGuestAgent, QMPQEMUSnapshotManager
from desktop_env.qemu_crash_logging import qemu_stderr_path, qemu_status_path, shell_exit_status_trap

from .candidate_execution import (
    execute_action_and_capture_post,
    execute_action_via_qga_for_owner,
    qmp_screenshot_bytes_for_owner,
)
from .settle import (
    capture_stable_state0,
    refresh_prepared_state0,
    settle_rollout_vm,
)
from .shared import (
    add_parallel_timing,
    is_valid_screenshot_bytes,
    make_candidate_timing,
    merge_parallel_timings,
    replay_state0_cursor,
)


logger = logging.getLogger("desktopenv.agent")
_QMP_SCREENSHOT_LOG_CONTEXT = "Parallel rollout QMP screendump"


def _execute_action_via_qga(
    self,
    qga_port: int,
    action_code: str,
) -> None:
    execute_action_via_qga_for_owner(self, QGAGuestAgent, qga_port, action_code)


def _qmp_screenshot_bytes(
    self, qmp_port: int, timeout: float = 10.0
) -> Optional[bytes]:
    return qmp_screenshot_bytes_for_owner(
        self, QMPQEMUSnapshotManager, qmp_port, timeout, _QMP_SCREENSHOT_LOG_CONTEXT
    )


def _http_screenshot_bytes(base_url: str, timeout: float = 5.0) -> Optional[bytes]:
    try:
        r = requests.get(f"{base_url}/screenshot", timeout=(2, timeout))
        if r.status_code == 200 and is_valid_screenshot_bytes(r.content):
            return r.content
        if r.status_code == 200 and r.content:
            logger.warning(
                "Parallel rollout HTTP screenshot returned invalid image bytes "
                "(url=%s, bytes=%d)",
                base_url,
                len(r.content),
            )
    except Exception:
        pass
    return None


def _rollout_qemu_screenshot_enabled(self) -> bool:
    return self._env_flag("GT_ROLLOUT_QEMU_SCREENSHOT", True)


def _rollout_screenshot_bytes(
    self,
    base_url: str,
    qmp_port: Optional[int] = None,
    timeout: float = 5.0,
) -> Optional[bytes]:
    if qmp_port and _rollout_qemu_screenshot_enabled(self):
        content = _qmp_screenshot_bytes(self, qmp_port, timeout=max(timeout, 10.0))
        if is_valid_screenshot_bytes(content):
            return content
        if content:
            logger.warning(
                "Parallel rollout QMP screenshot returned invalid image bytes "
                "(qmp_port=%s, bytes=%d); falling back to HTTP",
                qmp_port,
                len(content),
            )
    return _http_screenshot_bytes(base_url, timeout=timeout)


def _wait_for_rollout_screenshot_bytes(
    self,
    vm_idx: int,
    base_url: str,
    qmp_port: Optional[int] = None,
    timeout: float = 120.0,
) -> Optional[bytes]:
    t0 = time.time()
    while time.time() - t0 < timeout:
        content = _rollout_screenshot_bytes(
            self,
            base_url,
            qmp_port=qmp_port,
            timeout=5.0,
        )
        if content:
            logger.info(
                "Parallel rollout: VM %d screenshot ready after %.1fs",
                vm_idx,
                time.time() - t0,
            )
            return content
        time.sleep(0.5)
    return None


def _record_horizon_execution_failure(self, idx: int, reason: str) -> None:
    """Record follow-up capture failure for retention/finalization guards."""
    failures = getattr(self, "_horizon_capture_failures", None)
    required = max(
        idx + 1,
        len(getattr(self, "_port_pairs", []) or []),
        len(getattr(self, "_rollout_pids", []) or []),
    )
    pool = getattr(self, "_warm_pool", None)
    required = max(required, len(getattr(pool, "_pids", []) or []))
    if not isinstance(failures, list):
        failures = [False] * required
    elif len(failures) < required:
        failures.extend([False] * (required - len(failures)))
    failures[idx] = True
    self._horizon_capture_failures = failures
    logger.error(
        "Parallel rollout: candidate %d horizon capture failure: %s",
        idx,
        reason,
    )


def _valid_horizon_execution_result(result) -> bool:
    return (
        isinstance(result, (list, tuple))
        and len(result) >= 3
        and result[0] is not None
        and result[1] is not None
    )


def _launch_vm(
    self,
    vm_idx: int,
    apptainer_cmd: str,
    server_port: int,
    monitor_port: int,
) -> str:
    """Launch a single rollout QEMU VM. Returns the PID as a string."""
    preferred_log_path = qemu_stderr_path(
        "candidate", f"{vm_idx}_{server_port}_{monitor_port}"
    )
    fallback_log_path = Path(
        f"/tmp/rollout_vm_{os.getpid()}_{vm_idx}_{server_port}_{monitor_port}.log"
    )
    log_path = preferred_log_path or fallback_log_path
    if preferred_log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning(
                "Parallel rollout: QEMU log path unavailable (%s); using %s: %s",
                log_path,
                fallback_log_path,
                exc,
            )
            log_path = fallback_log_path
    status_path = (
        qemu_status_path("candidate", f"{vm_idx}_{server_port}_{monitor_port}")
        if log_path == preferred_log_path
        else None
    ) or log_path.with_suffix(".status.json")
    log_file = str(log_path)
    status_file = str(status_path)

    def _wrapped_command() -> str:
        status_trap = shell_exit_status_trap(status_file, role="candidate")
        # Candidates weigh 0 in the host VM count: the base VM's
        # OSWORLD_VM_WEIGHT already holds their room (gta1/preflight.py).
        # OSWORLD_MANAGED_VM names this (launching) host for the stale-VM
        # check (desktop_env/providers/singularity/orphan_cleanup.py).
        return (
            f"set +e; {status_trap}; export OSWORLD_VM_WEIGHT=0; "
            f"export OSWORLD_MANAGED_VM={shlex.quote(socket.gethostname())}; {apptainer_cmd}"
        )

    wrapped_command = _wrapped_command()
    logger.debug("Parallel rollout: launching VM %d cmd: %s", vm_idx, apptainer_cmd)

    def _publish_pid(pid_value: str) -> None:
        # Keep this operation local to the launch helper. The caller may be
        # interrupted immediately after _launch_vm returns, so publication
        # cannot be deferred to cold-rollout orchestration.
        rollout_pids = getattr(self, "_rollout_pids", None)
        if not isinstance(rollout_pids, list):
            rollout_pids = []
            self._rollout_pids = rollout_pids
        while len(rollout_pids) <= vm_idx:
            rollout_pids.append("")
        rollout_pids[vm_idx] = str(pid_value).strip()

    def _publish_pid_with_retry(pid_value: str) -> None:
        try:
            _publish_pid(pid_value)
        except BaseException:
            # If shutdown interrupts the slot store itself, retry once before
            # propagating the shutdown. This closes the final post-Popen gap
            # without swallowing the worker's original termination signal.
            _publish_pid(pid_value)
            raise

    if self.ssh_host:
        launch_script = (
            f"nohup setsid bash -c {shlex.quote(wrapped_command)} "
            f"</dev/null >{shlex.quote(log_file)} 2>&1 & echo $!"
        )
        pid = self._run_on_host(launch_script, timeout=15).strip()
        _publish_pid_with_retry(pid)
    else:
        proc = None
        try:
            try:
                log_fh = open(log_file, "w", encoding="utf-8")
            except OSError as exc:
                if log_path != fallback_log_path:
                    logger.warning(
                        "Parallel rollout: cannot open QEMU log %s; using %s: %s",
                        log_path,
                        fallback_log_path,
                        exc,
                    )
                    log_path = fallback_log_path
                    status_path = log_path.with_suffix(".status.json")
                    log_file = str(log_path)
                    status_file = str(status_path)
                    wrapped_command = _wrapped_command()
                    log_fh = open(log_file, "w", encoding="utf-8")
                else:
                    raise
            with log_fh:
                proc = subprocess.Popen(
                    ["bash", "-c", wrapped_command],
                    stdout=log_fh,
                    stderr=log_fh,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            pid = str(proc.pid)
        finally:
            # A signal can arrive after Popen has created the child but before
            # the normal assignment/return path. Publish from finally so the
            # child is still represented in cleanup ownership in that case.
            if proc is not None:
                _publish_pid_with_retry(str(proc.pid))

    logger.info(
        "Parallel rollout: launched VM %d (PID=%s, server=%d, monitor=%d, log=%s)",
        vm_idx,
        pid,
        server_port,
        monitor_port,
        log_file,
    )
    return pid


def _capture_state0_on_rollout_vm(
    self,
    vm_idx: int,
    base_url: str,
    qga_port: Optional[int] = None,
    qmp_port: Optional[int] = None,
    initial_frame: Optional[bytes] = None,
) -> Tuple[Optional[bytes], Dict]:
    """Capture one stable pre-action frame and its background work timing."""
    ct: Dict = make_candidate_timing()

    # Wait for a screenshot. Prefer QMP screendump when the rollout VM has a
    # QMP port; fall back to guest Flask for older HMP-only rollout VMs.
    t_state0 = time.time()
    initial_state0 = initial_frame
    if initial_state0 is None:
        initial_state0 = _wait_for_rollout_screenshot_bytes(
            self,
            vm_idx,
            base_url,
            qmp_port=qmp_port,
            timeout=120.0,
        )
    if initial_state0 is None:
        logger.warning("Parallel rollout: VM %d not responsive after 120s", vm_idx)
        ct["state0_capture_s"] = time.time() - t_state0
        ct["skipped"] = True
        return None, ct
    cursor_replayed = replay_state0_cursor(
        self,
        vm_idx,
        qga_port,
        getattr(self, "_execute_action_via_qga", None),
        base_url=base_url,
    )
    if cursor_replayed:
        replayed_frame = _rollout_screenshot_bytes(
            self,
            base_url,
            qmp_port=qmp_port,
            timeout=5.0,
        )
        if replayed_frame is not None:
            initial_state0 = replayed_frame
    state0_screenshot = capture_stable_state0(
        lambda: _rollout_screenshot_bytes(
            self,
            base_url,
            qmp_port=qmp_port,
            timeout=5.0,
        ),
        timing=ct,
        initial_frame=initial_state0,
    )
    ct["state0_capture_s"] = time.time() - t_state0
    if state0_screenshot is None:
        ct["skipped"] = True
    return state0_screenshot, ct


def _execute_on_rollout_vm(
    self,
    vm_idx: int,
    base_url: str,
    action_code: str,
    qga_port: Optional[int] = None,
    qmp_port: Optional[int] = None,
    prepared_state0: Optional[Tuple[Optional[bytes], Dict]] = None,
    is_app_launch: bool = False,
) -> Tuple[Optional[bytes], Optional[bytes], Dict]:
    """Capture/reuse State 0, execute one action, then capture State 1."""
    if prepared_state0 is None:
        state0_screenshot, ct = _capture_state0_on_rollout_vm(
            self,
            vm_idx,
            base_url,
            qga_port=qga_port,
            qmp_port=qmp_port,
        )
        # Initial candidate capture is synchronous and therefore fully blocks.
        ct["state0_wait_s"] = float(ct.get("state0_capture_s", 0.0) or 0.0)
    else:
        state0_screenshot, prepared_timing = prepared_state0
        ct = make_candidate_timing()
        if isinstance(prepared_timing, dict):
            ct.update(prepared_timing)
        state0_screenshot = refresh_prepared_state0(
            state0_screenshot,
            lambda: _rollout_screenshot_bytes(
                self,
                base_url,
                qmp_port=qmp_port,
                timeout=5.0,
            ),
            timing=ct,
        )

    if state0_screenshot is None:
        ct["skipped"] = True
        return None, None, ct

    pre_hash = (
        hashlib.md5(state0_screenshot).hexdigest()[:8] if state0_screenshot else None
    )
    logger.info(
        "Parallel rollout: VM %d pre-action hash=%s action=%r",
        vm_idx,
        pre_hash,
        (action_code or "")[:60],
    )

    launch_kwargs = {"is_app_launch": True} if is_app_launch else {}
    return execute_action_and_capture_post(
        idx=vm_idx,
        base_url=base_url,
        action_code=action_code,
        state0_screenshot=state0_screenshot,
        timing=ct,
        qga_port=qga_port,
        qga_requested=self._parallel_qga_requested(),
        qga_strict=self._parallel_qga_strict(),
        execute_via_qga=self._execute_action_via_qga,
        settle_label=f"parallel VM {vm_idx}",
        settle_screenshot_getter=(
            lambda: _rollout_screenshot_bytes(
                self,
                base_url,
                qmp_port=qmp_port,
                timeout=5.0,
            )
        ),
        post_screenshot_getter=(
            lambda timeout=10.0: _rollout_screenshot_bytes(
                self,
                base_url,
                qmp_port=qmp_port,
                timeout=timeout,
            )
        ),
        log_prefix="Parallel rollout: VM",
        pre_hash=pre_hash,
        settle_fn=settle_rollout_vm,
        **launch_kwargs,
    )


def prepare_live_state0(
    self,
    idx: int,
    initial_frame: Optional[bytes] = None,
) -> Tuple[Optional[bytes], Dict]:
    """Prepare follow-up State 0 while horizon policy/grounding runs."""
    if self._warm_pool is not None and self._warm_pool.is_warm:
        prepare = getattr(self._warm_pool, "prepare_state0", None)
        if callable(prepare):
            return prepare(idx, initial_frame=initial_frame)

    if idx < 0 or idx >= len(self._port_pairs):
        return None, make_candidate_timing(skipped=True)

    http_host = self.ssh_host or "localhost"
    server_port = self._port_pairs[idx][0]
    base_url = f"http://{http_host}:{server_port}"
    qmp_port = self._qmp_ports[idx] if idx < len(self._qmp_ports) else None
    qga_port = self._qga_ports[idx] if idx < len(self._qga_ports) else None
    return _capture_state0_on_rollout_vm(
        self,
        idx,
        base_url,
        qga_port=qga_port,
        qmp_port=qmp_port,
        initial_frame=initial_frame,
    )


def execute_live_actions(
    self,
    actions,
):
    """Execute another action layer on the currently live candidate VMs."""
    expected_k = len(actions)
    if self._warm_pool is not None and self._warm_pool.is_warm:
        try:
            results = self._warm_pool.execute_actions(actions)
        except BaseException as exc:
            for idx in range(expected_k):
                _record_horizon_execution_failure(
                    self, idx, f"warm action execution exception: {exc}"
                )
            raise
        if not isinstance(results, (list, tuple)) or len(results) != expected_k:
            actual_k = len(results) if isinstance(results, (list, tuple)) else 0
            for idx in range(expected_k):
                _record_horizon_execution_failure(
                    self,
                    idx,
                    f"short warm capture result ({actual_k}/{expected_k})",
                )
        else:
            for idx, result in enumerate(results):
                if not _valid_horizon_execution_result(result):
                    _record_horizon_execution_failure(
                        self,
                        idx,
                        "missing warm state0/post capture",
                    )
        manager_timing = getattr(self, "_last_rollout_manager_timing", None)
        if isinstance(manager_timing, dict):
            merge_parallel_timings(
                manager_timing,
                getattr(self._warm_pool, "_last_manager_timing", None),
            )
        return results

    k = min(len(actions), len(self._port_pairs))
    if k == 0:
        for idx in range(expected_k):
            _record_horizon_execution_failure(
                self,
                idx,
                f"missing cold candidate result (0/{expected_k})",
            )
        return []

    http_host = self.ssh_host or "localhost"
    results = [(None, None, make_candidate_timing(skipped=True)) for _ in range(k)]
    manager_timing = getattr(self, "_last_rollout_manager_timing", None)
    t_phase = time.time()
    with ThreadPoolExecutor(max_workers=k) as executor:
        futures = {}
        for idx in range(k):
            server_port = self._port_pairs[idx][0]
            base_url = f"http://{http_host}:{server_port}"
            action_code = actions[idx].get("action", "")
            is_app_launch = bool(actions[idx].get("is_app_launch", False))
            qga_port = self._qga_ports[idx] if idx < len(self._qga_ports) else None
            qmp_port = self._qmp_ports[idx] if idx < len(self._qmp_ports) else None
            execute_kwargs = {
                "qga_port": qga_port,
                "qmp_port": qmp_port,
            }
            if is_app_launch:
                execute_kwargs["is_app_launch"] = True
            futures[
                executor.submit(
                    self._execute_on_rollout_vm,
                    idx,
                    base_url,
                    action_code,
                    **execute_kwargs,
                )
            ] = idx
        for future in as_completed(futures):
            idx = futures[future]
            try:
                results[idx] = future.result()
            except BaseException as exc:
                _record_horizon_execution_failure(
                    self, idx, f"cold action execution exception: {exc}"
                )
                logger.error(
                    "Parallel rollout: VM %d follow-up action exception: %s",
                    idx,
                    exc,
                )
                if not isinstance(exc, Exception):
                    raise
    for idx in range(expected_k):
        if idx >= k:
            _record_horizon_execution_failure(
                self,
                idx,
                f"missing cold candidate result ({k}/{expected_k})",
            )
        elif not _valid_horizon_execution_result(results[idx]):
            _record_horizon_execution_failure(
                self,
                idx,
                "missing cold state0/post capture",
            )
    if isinstance(manager_timing, dict):
        add_parallel_timing(
            manager_timing,
            "parallel_candidate_workers_s",
            time.time() - t_phase,
        )
    return results


def execute_live_action(
    self,
    idx: int,
    action,
    *,
    prepared_state0: Optional[Tuple[Optional[bytes], Dict]] = None,
) -> Tuple[Optional[bytes], Optional[bytes], Dict]:
    """Execute one follow-up action on one already-live candidate VM."""
    if self._warm_pool is not None and self._warm_pool.is_warm:
        execute_one = getattr(self._warm_pool, "execute_action", None)
        if callable(execute_one):
            if prepared_state0 is None:
                return execute_one(idx, action)
            return execute_one(idx, action, prepared_state0=prepared_state0)

    if idx < 0 or idx >= len(self._port_pairs):
        return None, None, make_candidate_timing(skipped=True)

    http_host = self.ssh_host or "localhost"
    server_port = self._port_pairs[idx][0]
    base_url = f"http://{http_host}:{server_port}"
    action_code = action.get("action", "") if isinstance(action, dict) else ""
    is_app_launch = (
        bool(action.get("is_app_launch", False)) if isinstance(action, dict) else False
    )
    qga_port = self._qga_ports[idx] if idx < len(self._qga_ports) else None
    qmp_port = self._qmp_ports[idx] if idx < len(self._qmp_ports) else None
    execute_kwargs = {
        "qga_port": qga_port,
        "qmp_port": qmp_port,
        "prepared_state0": prepared_state0,
    }
    if is_app_launch:
        execute_kwargs["is_app_launch"] = True
    return self._execute_on_rollout_vm(
        idx,
        base_url,
        action_code,
        **execute_kwargs,
    )
