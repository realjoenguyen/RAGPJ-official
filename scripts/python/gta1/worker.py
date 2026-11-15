"""Worker main loop for run_multienv_gta1.

Split into three modules:
  - worker_helpers: utility functions (env creation, monitor labels, cleanup, etc.)
  - worker_task: single-task execution (RAG, error handling, _process_single_task)
  - worker: main worker loop (run_env_tasks_qwen) and backward-compat re-exports
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
import os
import signal
import threading
import time
from multiprocessing import current_process
from queue import Empty, Queue

from desktop_env.providers.base import GT_ROLLOUT_RAM_SIZE
from desktop_env.qga_policy import disable_qga_control_plane_for_normal_vm
from mm_agents.gta1.gta1_agent import GTA1Agent
from mm_agents.gta1.gta1_agent_rwom import GTA1AgentRWoM
from mm_agents.gta1.utils.prompt_screenshot_dedupe import (
    set_prompt_screenshot_dedupe_enabled,
)
from gta1.aws_utils import InstanceFailedError
from gta1.failure_categories import build_task_failure_payload, write_task_failure
from gta1.provider_pool import ProviderPool, SlotLock
from gta1.preflight import (
    docker_host_has_enough_available_ram as _docker_host_has_enough_available_ram,
    format_ram_bytes as _format_ram_bytes,
    get_worker_singularity_host as _get_worker_singularity_host,
    is_singularity_host_reachable as _is_singularity_host_reachable,
    wait_for_vllm_in_worker as _wait_for_vllm_in_worker,
)
from gta1.sb_dataset import is_scienceboard

# Re-export from worker_helpers for backward compatibility
from gta1.worker_helpers import (  # noqa: F401
    TASK_QUEUE_TIMEOUT,
    _get_combined_model_name,
    _get_example_result_dir,
    _create_desktop_env,
    _register_env_for_run,
    _write_worker_current_task,
    _clear_worker_current_task,
    _write_task_vm_host,
    _ensure_result_dir,
    _ensure_prompts_log_path,
    _mirror_desktopenv_logs_to_runtime_log,
    _setup_singularity_worker_env,
    _worker_cleanup,
    _final_snapshot_cleanup_with_retry,
    WorkerShutdown,
    _log_process_error,
    _task_requires_proxy,
    _temporary_task_cpu_cores_override,
    _temporary_task_ram_size_override,
    process_signal_handler,
)


def configure_worker_qemu_logging(*args, **kwargs):
    """Load optional crash logging only when a worker actually starts."""
    try:
        from desktop_env.qemu_crash_logging import (
            configure_worker_qemu_logging as _configure,
        )
    except ImportError:
        return None
    return _configure(*args, **kwargs)


def _process_single_task(*args, **kwargs):
    """Lazily dispatch task execution for compatibility with import shims."""
    from gta1.worker_task import _process_single_task as _process

    return _process(*args, **kwargs)


def _record_task_wall_timeout(*args, **kwargs):
    """Lazily dispatch timeout recording for compatibility with import shims."""
    from gta1.worker_task import _record_task_wall_timeout as _record

    return _record(*args, **kwargs)


logger = logging.getLogger("desktopenv.worker")

_PROVIDER_RETRY_DELAY_SECONDS = 10
# Warn every N provider-slot retries (N * delay seconds of waiting) so a
# provider that never yields a slot is visible in the run log.
_PROVIDER_WAIT_WARN_EVERY = int(os.environ.get("OSWORLD_PROVIDER_WAIT_WARN_EVERY", "6"))
_MAX_ENV_CREATION_RETRIES = 1
_RETRYABLE_ENV_CREATION_CATEGORIES = frozenset(
    {
        "host_pressure",
        "host_unavailable",
        "vm_startup",
        "vm_unreachable",
    }
)
_PERMANENT_ENV_CREATION_ERROR_TYPES = frozenset(
    {
        "AssertionError",
        "FileNotFoundError",
        "ImportError",
        "KeyError",
        "ModuleNotFoundError",
        "PermissionError",
        "TypeError",
        "ValueError",
    }
)


def _env_creation_failure_is_retryable(payload: dict) -> bool:
    """Return True only for recognized transient VM creation failures."""
    if payload.get("error_type") in _PERMANENT_ENV_CREATION_ERROR_TYPES:
        return False
    return payload.get("category") in _RETRYABLE_ENV_CREATION_CATEGORIES


def _setup_gt_rollout_env(args):
    """Set env vars for GT-Rollout snapshot support and reduced RAM."""
    if not getattr(args, "gt_rollout", False):
        disable_qga_control_plane_for_normal_vm()
        return
    os.environ["OSWORLD_GT_ROLLOUT_ACTIVE"] = "1"
    os.environ.setdefault("ENABLE_SNAPSHOTS", "1")
    os.environ["OSWORLD_SAVE_INIT_STATE"] = "0"
    os.environ.setdefault("RAM_SIZE", GT_ROLLOUT_RAM_SIZE)
    os.environ.setdefault("CPU_CORES", "2")
    # Keep rollout worker env explicit even though shared desktop setup enables
    # VLC determinism for normal runs too.
    os.environ.setdefault("OSWORLD_VLC_DETERMINISTIC", "1")
    logger.info(
        "GT-Rollout: ENABLE_SNAPSHOTS=%s, OSWORLD_SAVE_INIT_STATE=%s, RAM_SIZE=%s, CPU_CORES=%s, OSWORLD_VLC_DETERMINISTIC=%s",
        os.environ["ENABLE_SNAPSHOTS"],
        os.environ["OSWORLD_SAVE_INIT_STATE"],
        os.environ["RAM_SIZE"],
        os.environ["CPU_CORES"],
        os.environ["OSWORLD_VLC_DETERMINISTIC"],
    )


def _preflight_check(args, worker_index):
    """Check host reachability / Docker RAM before creating agent or claiming tasks.

    Returns True if worker should proceed, False if it should exit.
    """
    provider = getattr(args, "provider_name", None)
    if provider == "singularity":
        host = _get_worker_singularity_host(args, worker_index)
        if host:
            reachable, detail = _is_singularity_host_reachable(host)
            if not reachable:
                logger.warning(
                    "%s: singularity host %s unreachable (%s). Exiting worker.",
                    current_process().name,
                    host,
                    detail or "SSH probe failed",
                )
                return False
    elif provider == "docker":
        ram_ok, avail, thresh, _ = _docker_host_has_enough_available_ram()
        if not ram_ok:
            logger.warning(
                "%s: Docker host RAM %s < %s. Exiting worker.",
                current_process().name,
                _format_ram_bytes(avail),
                _format_ram_bytes(thresh),
            )
            return False
    return True


def _should_exit_autoscaler(max_active_workers, worker_index, args):
    """Return True if this worker should exit due to vLLM autoscaler throttle."""
    if max_active_workers is None or worker_index < max_active_workers.value:
        return False
    logger.info(
        "%s: vLLM autoscaler throttled (worker %d >= max_active %d, provider=%s). "
        "Exiting cleanly.",
        current_process().name,
        worker_index,
        max_active_workers.value,
        getattr(args, "provider_name", "unknown"),
    )
    return True


def _try_create_env(
    args,
    active_environments,
    run_instance_ids,
    run_dir,
    *,
    save_init_snapshot=True,
    provider_lock: SlotLock | None = None,
):
    """Create a DesktopEnv. Returns env on success, None on failure."""
    registered = False
    launch_accepted = False

    def _register_created_env(created_env):
        nonlocal registered
        if registered:
            return
        _register_env_for_run(created_env, args, run_instance_ids, run_dir)
        registered = True

    def _on_launch_accepted(created_env):
        nonlocal launch_accepted
        if provider_lock is not None and not launch_accepted:
            provider_lock.on_launch_accepted()
            launch_accepted = True
        _register_created_env(created_env)

    try:
        env = _create_desktop_env(
            args,
            on_launch_accepted=_on_launch_accepted,
            save_init_snapshot=save_init_snapshot,
        )
        setattr(args, "_last_env_creation_error_type", "")
        setattr(args, "_last_env_creation_error", "")
        active_environments.append(env)
        _register_created_env(env)
        if provider_lock is not None:
            provider_lock.mark_ready()
            hold = getattr(provider_lock, "hold_capacity", None)
            if hold is not None:
                env.restart_hold = hold
        return env
    except Exception as e:
        if provider_lock is not None:
            provider_lock.mark_failed()
        setattr(args, "_last_env_creation_error_type", e.__class__.__name__)
        setattr(args, "_last_env_creation_error", str(e))
        logger.warning("%s: env creation failed: %s", current_process().name, e)
        return None


def _return_task_to_queue(
    task_queue,
    item,
    remaining_tasks,
    remaining_tasks_lock,
    *,
    quiet: bool = False,
) -> bool:
    """Put a claimed task back when this worker cannot run it after all."""
    try:
        task_queue.put(item)
        if remaining_tasks is not None and remaining_tasks_lock is not None:
            with remaining_tasks_lock:
                remaining_tasks.value += 1
        if not quiet:
            logger.info(
                "%s: returned task %s/%s to queue.",
                current_process().name,
                item[0],
                item[1],
            )
        return True
    except Exception as e:
        if not quiet:
            logger.error(
                "%s: FAILED to return task %s/%s to queue; claim remains unresolved: %s",
                current_process().name,
                item[0],
                item[1],
                e,
            )
        return False


def _assigned_host_is_reachable(args, worker_index: int) -> bool:
    """Fast reachability check for this worker's assigned launch host."""
    if getattr(args, "provider_name", None) != "singularity":
        return True
    host = _get_worker_singularity_host(args, worker_index)
    if not host:
        return True
    reachable, detail = _is_singularity_host_reachable(host)
    if reachable:
        return True
    logger.warning(
        "%s: singularity host %s unreachable (%s). Skipping this host.",
        current_process().name,
        host,
        detail or "SSH probe failed",
    )
    return False


def _last_env_creation_failed_on_remote_host(args) -> bool:
    return (
        getattr(args, "_last_env_creation_error_type", "")
        == "SingularityRemoteHostUnavailableError"
    )


def _build_provider_pool(args, worker_index: int | None = None):
    config = getattr(args, "_provider_pool_config", None)
    if not config:
        return None

    worker_providers = getattr(args, "_worker_providers", None)
    if worker_index is not None and worker_providers is not None:
        if not 0 <= worker_index < len(worker_providers):
            logger.error(
                "Worker %d has no static provider assignment (workers=%d)",
                worker_index,
                len(worker_providers),
            )
            return None
        provider_name = worker_providers[worker_index]
        host = None
        worker_hosts = getattr(args, "_worker_singularity_hosts", None)
        if provider_name == "singularity" and worker_hosts is not None:
            host = worker_hosts[worker_index]
        config = [
            entry
            for entry in config
            if entry.get("provider") == provider_name and entry.get("host") == host
        ][:1]
        if not config:
            logger.error(
                "Worker %d assignment %s/%s has no provider config",
                worker_index,
                provider_name,
                host,
            )
            return None
    try:
        return ProviderPool.from_config(config)
    except Exception as e:
        logger.warning("Provider pool unavailable; using static provider: %s", e)
        return None


def _current_server_label(args) -> str | None:
    return (
        getattr(args, "current_server", None)
        or os.environ.get("CURRENT_SERVER")
        or None
    )


def _apply_provider_slot(
    args, slot, worker_index: int, num_workers: int, port_offset: int
):
    args.provider_name = slot.provider_name
    if (
        slot.provider_name in ("docker", "singularity")
        and getattr(args, "client_password", None) == "osworld-public-evaluation"
    ):
        args.client_password = "password"
    if slot.provider_name == "singularity":
        _setup_singularity_worker_env(
            args,
            worker_index,
            num_workers,
            port_offset,
            override_host=slot.host,
        )


def _acquire_provider_for_task(
    provider_pool,
    args,
    item,
    worker_index: int,
    num_workers: int,
    port_offset: int,
):
    if provider_pool is None:
        return None
    acquired = provider_pool.acquire_slot(
        task_requires_proxy=_task_requires_proxy(args, item),
        current_server=_current_server_label(args),
    )
    if acquired is None:
        return None
    slot, lock = acquired
    _apply_provider_slot(args, slot, worker_index, num_workers, port_offset)
    return lock


_TASK_TIMEOUT = int(
    os.environ.get("TASK_TIMEOUT_SECONDS", str(4 * 60 * 60 + 15 * 60))
)  # 4 hour step budget plus 15 minutes for setup/evaluation

# Max time to wait for env.close() to finish before giving up. close() can
# itself hang (HTTP shutdown call, SSH kill) so we cap it to keep the worker
# responsive. If it exceeds this, we rely on VM_TIMEOUT_SECONDS to reap qemu.
_ENV_CLOSE_WATCHDOG_SEC = int(os.environ.get("ENV_CLOSE_WATCHDOG_SEC", "30"))
_GT_TASK_WALL_LIMIT_DEFAULT_SECONDS = 4 * 60 * 60
_GT_ROLLOUT_CANCEL_GRACE_DEFAULT_SECONDS = 1.0
_GT_ROLLOUT_GRACE_MAX_SECONDS = 5.0
_GT_ROLLOUT_REQUEUE_GRACE_DEFAULT_SECONDS = 1.0
_GT_ROLLOUT_CLEANUP_GRACE_DEFAULT_SECONDS = 30.0
_GT_ROLLOUT_CLEANUP_GRACE_MAX_SECONDS = 120.0
_GT_ROLLOUT_OWNERSHIP_SNAPSHOT_INTERVAL_DEFAULT_SECONDS = 0.1
_GT_ROLLOUT_OWNERSHIP_SNAPSHOT_STOP_GRACE_SECONDS = 5.0


class _GTTaskTimeout(BaseException):
    """Owner-thread GT deadline that ordinary task handlers cannot swallow."""

    # Must bypass ``except Exception`` blocks inside task/evaluation code. The
    # owner-thread target catches this explicitly below, then enters cleanup.


class WorkerCleanupError(RuntimeError):
    """Final task teardown could not be confirmed; stop before next task."""


class _TaskClaim:
    """Single-owner claim state used to make task transitions idempotent.

    Queue ``put`` and the shared remaining counter cannot form one remote
    transaction. Once a return attempt starts, an uncertain/partial result is
    therefore terminal: never retry it and risk duplicating the task. The
    worker then fails closed and the supervisor reports unresolved work.
    """

    _IDLE = "idle"
    _ACTIVE = "active"
    _COMPLETED = "completed"
    _RETURNING = "returning"
    _RETURNED = "returned"
    _UNCERTAIN = "uncertain"

    def __init__(self, task_queue, remaining_tasks, remaining_tasks_lock):
        self.task_queue = task_queue
        self.remaining_tasks = remaining_tasks
        self.remaining_tasks_lock = remaining_tasks_lock
        self.item = None
        self.state = self._IDLE

    @property
    def active(self) -> bool:
        return self.state in (self._ACTIVE, self._RETURNING, self._UNCERTAIN)

    def arm(self, item) -> None:
        if self.state != self._IDLE:
            raise WorkerCleanupError(
                f"worker-fatal: attempted to claim task while claim state is {self.state}"
            )
        self.item = item
        self.state = self._ACTIVE

    def mark_completed(self) -> None:
        if self.state == self._ACTIVE:
            self.state = self._COMPLETED
        elif self.state not in (self._COMPLETED, self._IDLE):
            raise WorkerCleanupError(
                f"worker-fatal: cannot complete task in claim state {self.state}"
            )

    def requeue_once(self, *, quiet: bool = False) -> bool:
        if self.state in (self._IDLE, self._COMPLETED, self._RETURNED):
            return True
        if self.state != self._ACTIVE:
            # A put/counter operation may have partially succeeded. Do not
            # retry an operation whose remote outcome is unknown.
            return False

        self.state = self._RETURNING
        try:
            returned = _return_task_to_queue(
                self.task_queue,
                self.item,
                self.remaining_tasks,
                self.remaining_tasks_lock,
                quiet=quiet,
            )
        except BaseException as exc:
            self.state = self._UNCERTAIN
            if not quiet:
                logger.critical(
                    "%s: task %s/%s return interrupted with unknown queue outcome: %s",
                    current_process().name,
                    self.item[0],
                    self.item[1],
                    exc,
                )
            return False
        if not returned:
            self.state = self._UNCERTAIN
            return False
        self.state = self._RETURNED
        return True

    def reset(self) -> None:
        if self.state not in (self._IDLE, self._COMPLETED, self._RETURNED):
            raise WorkerCleanupError(
                f"worker-fatal: cannot reset unresolved claim in state {self.state}"
            )
        self.item = None
        self.state = self._IDLE


@contextmanager
def _shutdown_signals_blocked_for_claim():
    """Make dequeue, local arm, and shared accounting one owner transition.

    A worker signal can be delivered only after the item is represented by the
    local claim. If signal masking is unavailable or fails, fail closed before
    removing an item rather than risk an unowned dequeue.
    """
    pthread_sigmask = getattr(signal, "pthread_sigmask", None)
    if not callable(pthread_sigmask):
        raise WorkerCleanupError(
            "worker-fatal: cannot make task dequeue/claim transition signal-safe"
        )
    shutdown_signals = {
        sig
        for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None))
        if sig is not None
    }
    previous_mask = pthread_sigmask(signal.SIG_BLOCK, shutdown_signals)
    try:
        yield
    finally:
        # A pending WorkerShutdown may be raised here, after claim.arm and the
        # counter decrement have completed; the outer finally requeues it.
        pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def _gt_task_wall_limit_seconds(args):
    configured = getattr(
        args, "task_wall_limit_seconds", _GT_TASK_WALL_LIMIT_DEFAULT_SECONDS
    )
    if configured is None:
        return None
    try:
        return float(configured)
    except (TypeError, ValueError):
        logger.warning(
            "Invalid task_wall_limit_seconds=%r; using %.0fs",
            configured,
            _GT_TASK_WALL_LIMIT_DEFAULT_SECONDS,
        )
        return float(_GT_TASK_WALL_LIMIT_DEFAULT_SECONDS)


def _run_gt_target_with_watchdog(target, *, deadline_seconds: float | None) -> None:
    """Run GT task on owner thread with an interruptible wall deadline.

    A replacement task is never started while this target is running. The
    signal raises in the owner thread, so cleanup runs after target unwinds and
    no daemon continuation can mutate the shared DesktopEnv/agent. Python and
    signal-interruptible blocking calls receive the deadline; an extension
    that ignores signals can still delay the process, which is why this is not
    implemented with an unsafe daemon thread.
    """
    if deadline_seconds is None or deadline_seconds <= 0:
        target()
        return
    if (
        not hasattr(signal, "setitimer")
        or threading.current_thread() is not threading.main_thread()
    ):
        # Worker production path runs on main thread. Non-main callers keep
        # owner-thread semantics rather than creating a mutating timeout thread.
        target()
        return

    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    started = time.monotonic()
    timeout_error = [None]
    target_returned = False

    def _raise_timeout(_signum, _frame):
        raise _GTTaskTimeout("GT task wall-time deadline reached")

    def _ignore_teardown_alarm(_signum, _frame):
        """Keep a late watchdog alarm from interrupting handler restoration."""

    def _remember_timeout(exc):
        if timeout_error[0] is None and not target_returned:
            timeout_error[0] = exc

    def _restore_watchdog():
        # Switch away from _raise_timeout before cancellation. A SIGALRM that
        # is already pending, or arrives while setitimer(0) runs, must not
        # leave the owner with the deadline handler installed.
        signal.signal(signal.SIGALRM, _ignore_teardown_alarm)
        try:
            signal.setitimer(signal.ITIMER_REAL, 0, 0)
        finally:
            # Restore the caller's handler even if disarming is interrupted by
            # an implementation-specific signal race.
            signal.signal(signal.SIGALRM, previous_handler)

        if previous_timer[0] > 0:
            elapsed = time.monotonic() - started
            remaining = previous_timer[0] - elapsed
            if remaining > 0:
                signal.setitimer(
                    signal.ITIMER_REAL,
                    remaining,
                    previous_timer[1],
                )
            else:
                # Do not resurrect an already-expired timer with the 1ms
                # floor used for the new GT deadline.
                signal.setitimer(signal.ITIMER_REAL, 0, 0)

    try:
        signal.signal(signal.SIGALRM, _raise_timeout)
        signal.setitimer(signal.ITIMER_REAL, max(0.001, deadline_seconds - started))
        target()
        target_returned = True
    except _GTTaskTimeout as exc:
        # A direct caller may allow the owner-thread timeout to escape. The
        # normal worker target catches it and records timed_out itself.
        _remember_timeout(exc)
    finally:
        # The first signal can race the transition to the inert teardown
        # handler. Retry once after capturing that deadline exception; the
        # second attempt runs with the inert handler in the normal POSIX path.
        try:
            _restore_watchdog()
        except _GTTaskTimeout as exc:
            _remember_timeout(exc)
            try:
                _restore_watchdog()
            except _GTTaskTimeout as retry_exc:
                _remember_timeout(retry_exc)

    if timeout_error[0] is not None:
        raise timeout_error[0]


def _close_watchdog(env, logger, context: str) -> None:
    """Call env.close() in a daemon thread with a hard timeout.

    Always returns — never raises. Logs the outcome (ok / errored / hung).
    """
    import threading as _threading

    result = {"ok": False, "err": None}

    def _target():
        try:
            env.close()
            result["ok"] = True
        except Exception as e:
            result["err"] = e

    t = _threading.Thread(target=_target, daemon=True, name=f"env-close-{context}")
    t.start()
    t.join(timeout=_ENV_CLOSE_WATCHDOG_SEC)
    if t.is_alive():
        logger.warning(
            "%s: env.close() hung >%ds for %s; abandoning "
            "(relying on VM_TIMEOUT_SECONDS to reap qemu)",
            current_process().name,
            _ENV_CLOSE_WATCHDOG_SEC,
            context,
        )
    elif result["err"] is not None:
        logger.warning(
            "%s: env.close() errored for %s: %s",
            current_process().name,
            context,
            result["err"],
        )
    else:
        logger.info("%s: env.close() succeeded for %s", current_process().name, context)


def _wait_for_gt_rollout_workers(agent) -> bool:
    """Allow canceled candidate workers a bounded chance to finish.

    A worker with live candidate threads must not reuse its agent/VM for the
    next task. If a helper ignores cancellation, the caller fails closed after
    this short grace period and the process supervisor can reap the worker.
    """
    done = getattr(agent, "_gt_rollout_workers_done", None)
    if done is None:
        return True
    wait = getattr(done, "wait", None)
    if not callable(wait):
        logger.error("GT-Rollout candidate worker completion signal is invalid")
        return False
    try:
        grace = float(
            os.environ.get(
                "GT_ROLLOUT_CANCEL_GRACE_SECONDS",
                str(_GT_ROLLOUT_CANCEL_GRACE_DEFAULT_SECONDS),
            )
        )
    except (TypeError, ValueError):
        grace = _GT_ROLLOUT_CANCEL_GRACE_DEFAULT_SECONDS
    grace = min(max(0.0, grace), _GT_ROLLOUT_GRACE_MAX_SECONDS)

    result = []

    def _wait():
        try:
            result.append(bool(wait(timeout=grace)))
        except BaseException:
            result.append(False)

    waiter = threading.Thread(
        target=_wait,
        daemon=True,
        name="gt-rollout-worker-wait",
    )
    try:
        waiter.start()
        waiter.join(timeout=grace)
    except BaseException:
        return False
    return bool(result and result[0] and not waiter.is_alive())


def _gt_rollout_ownership_snapshot_path(run_dir, worker_index: int) -> str:
    return os.path.join(run_dir, f"worker_{worker_index}_gt_ownership.json")


class _GTRolloutOwnershipSnapshot:
    """Continuously persist plain ownership data while GT work is running."""

    def __init__(self, run_dir, worker_index: int, env, agent, item):
        self.run_dir = run_dir
        self.worker_index = worker_index
        self.env = env
        self.agent = agent
        self.item = item
        self.stop_event = threading.Event()
        self.thread = None

    def _write(self) -> None:
        if not self.run_dir:
            return
        try:
            from gta1.worker_helpers import (
                _collect_cleanup_ownership,
                _minimal_cleanup_ownership,
            )

            try:
                ownership = _collect_cleanup_ownership(
                    self.agent, self.env, self.worker_index
                )
            except BaseException:
                ownership = _minimal_cleanup_ownership(
                    self.agent, self.env, self.worker_index
                )
            payload = {
                "worker_index": self.worker_index,
                "worker_pid": os.getpid(),
                "task_type": self.item[0],
                "task_id": self.item[1],
                "updated_at": time.time(),
                "ownership": ownership,
            }
            path = _gt_rollout_ownership_snapshot_path(self.run_dir, self.worker_index)
            tmp_path = f"{path}.tmp-{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as snapshot_file:
                json.dump(payload, snapshot_file, sort_keys=True)
                snapshot_file.flush()
                os.fsync(snapshot_file.fileno())
            os.replace(tmp_path, path)
        except BaseException:
            # The previous complete snapshot remains authoritative if a
            # manager attribute or filesystem operation is unavailable.
            try:
                if "tmp_path" in locals():
                    os.unlink(tmp_path)
            except OSError:
                pass

    def _run(self) -> None:
        try:
            interval = float(
                os.environ.get(
                    "GT_ROLLOUT_OWNERSHIP_SNAPSHOT_INTERVAL_SECONDS",
                    str(_GT_ROLLOUT_OWNERSHIP_SNAPSHOT_INTERVAL_DEFAULT_SECONDS),
                )
            )
        except (TypeError, ValueError):
            interval = _GT_ROLLOUT_OWNERSHIP_SNAPSHOT_INTERVAL_DEFAULT_SECONDS
        interval = max(0.01, interval)
        while not self.stop_event.wait(interval):
            self._write()

    def start(self) -> None:
        if not self.run_dir:
            return
        # Capture the pre-thread owner state synchronously. Later snapshots
        # enrich it with candidate pids/ports as the manager creates them.
        self._write()
        self.thread = threading.Thread(
            target=self._run,
            daemon=True,
            name=f"gt-ownership-{self.worker_index}",
        )
        self.thread.start()

    def stop(self) -> bool:
        self.stop_event.set()
        if self.thread is None:
            return True
        self.thread.join(timeout=_GT_ROLLOUT_OWNERSHIP_SNAPSHOT_STOP_GRACE_SECONDS)
        return not self.thread.is_alive()


def _abort_gt_rollout_worker(
    run_dir, worker_index: int, env, agent, reason: str
) -> None:
    """Terminate a contaminated worker; supervisor reaps its snapshot."""
    # Do not perform manager/env cleanup, logging, or child creation here.
    # The current-task marker and continuously persisted ownership snapshot
    # remain for the supervisor after this process exits.
    del run_dir, worker_index, env, agent, reason
    os._exit(1)


def _bounded_grace_seconds(env_name: str, default: float, maximum: float) -> float:
    try:
        value = float(os.environ.get(env_name, str(default)))
    except (TypeError, ValueError):
        value = default
    return min(max(0.0, value), maximum)


def _run_callback_with_grace(
    callback,
    *,
    env_name: str,
    default: float,
    maximum: float,
    thread_name: str,
) -> bool:
    outcome = []

    def _invoke():
        try:
            outcome.append(bool(callback()))
        except BaseException:
            outcome.append(False)

    thread = threading.Thread(target=_invoke, daemon=True, name=thread_name)
    thread.start()
    thread.join(timeout=_bounded_grace_seconds(env_name, default, maximum))
    return bool(outcome and outcome[0] and not thread.is_alive())


def _requeue_before_abort(callback, worker_index: int) -> bool:
    if not callable(callback):
        return False
    return _run_callback_with_grace(
        callback,
        env_name="GT_ROLLOUT_REQUEUE_GRACE_SECONDS",
        default=_GT_ROLLOUT_REQUEUE_GRACE_DEFAULT_SECONDS,
        maximum=_GT_ROLLOUT_GRACE_MAX_SECONDS,
        thread_name=f"gt-requeue-{worker_index}",
    )


def _cleanup_owner(agent, reason: str) -> None:
    invalidate = getattr(agent, "invalidate_warm_pool", None)
    if callable(invalidate):
        invalidate(reason)
    if not _final_snapshot_cleanup_with_retry(agent, logger, reason):
        raise WorkerCleanupError(
            f"worker-fatal: unable to confirm final cleanup after {reason}"
        )


def _abort_contaminated_worker(
    run_dir, worker_index, env, agent, reason: str, on_task_requeue=None
) -> None:
    if getattr(agent, "_gt_rollout_abort_started", False):
        return
    try:
        setattr(agent, "_gt_rollout_abort_started", True)
    except (AttributeError, TypeError):
        pass
    _requeue_before_abort(on_task_requeue, worker_index)
    _abort_gt_rollout_worker(run_dir, worker_index, env, agent, reason)


def _cleanup_owner_with_deadline(
    agent,
    run_dir,
    worker_index: int,
    env,
    reason: str,
    on_task_requeue=None,
) -> None:
    """Bound GT manager cleanup so a stuck transport cannot retain a worker."""
    outcome = []

    def _cleanup():
        try:
            _cleanup_owner(agent, reason)
        except BaseException as exc:
            outcome.append(exc)

    grace = _bounded_grace_seconds(
        "GT_ROLLOUT_CLEANUP_GRACE_SECONDS",
        _GT_ROLLOUT_CLEANUP_GRACE_DEFAULT_SECONDS,
        _GT_ROLLOUT_CLEANUP_GRACE_MAX_SECONDS,
    )
    cleanup_thread = threading.Thread(
        target=_cleanup,
        daemon=True,
        name=f"gt-cleanup-{worker_index}",
    )
    try:
        setattr(agent, "_gt_rollout_cleanup_thread", cleanup_thread)
    except (AttributeError, TypeError):
        pass
    cleanup_thread.start()
    try:
        cleanup_thread.join(timeout=grace)
    except BaseException:
        if cleanup_thread.is_alive():
            _abort_contaminated_worker(
                run_dir,
                worker_index,
                env,
                agent,
                f"{reason} cleanup interrupted",
                on_task_requeue,
            )
        raise
    if cleanup_thread.is_alive():
        logger.critical(
            "%s: GT-Rollout manager cleanup exceeded %.1fs; aborting worker.",
            current_process().name,
            grace,
        )
        _abort_contaminated_worker(
            run_dir,
            worker_index,
            env,
            agent,
            f"{reason} cleanup deadline",
            on_task_requeue,
        )
        return
    try:
        if getattr(agent, "_gt_rollout_cleanup_thread", None) is cleanup_thread:
            delattr(agent, "_gt_rollout_cleanup_thread")
    except (AttributeError, TypeError):
        pass
    if outcome:
        raise outcome[0]


def _barrier_before_cleanup(
    agent,
    run_dir,
    worker_index: int,
    env,
    reason: str,
    on_task_requeue=None,
) -> None:
    if getattr(agent, "_gt_rollout_abort_started", False):
        return
    if _wait_for_gt_rollout_workers(agent):
        return
    _abort_contaminated_worker(
        run_dir,
        worker_index,
        env,
        agent,
        reason,
        on_task_requeue,
    )


def _cleanup_agent_after_failure(
    args,
    agent,
    run_dir,
    worker_index: int,
    env,
    reason: str,
    on_task_requeue=None,
) -> None:
    """Destroy warm ownership and active snapshots before replacing env."""
    _barrier_before_cleanup(
        agent,
        run_dir,
        worker_index,
        env,
        reason,
        on_task_requeue,
    )
    if getattr(args, "gt_rollout", False):
        _cleanup_owner_with_deadline(
            agent,
            run_dir,
            worker_index,
            env,
            reason,
            on_task_requeue,
        )
    else:
        _cleanup_owner(agent, reason)


def _capture_qemu_crash_bundle(
    example_result_dir, error: BaseException | None, reason: str, env, agent, args
) -> None:
    try:
        from desktop_env.qemu_crash_logging import write_qemu_crash_bundle

        write_qemu_crash_bundle(
            example_result_dir,
            error or RuntimeError(reason),
            env=env,
            agent=agent,
            args=args,
            logger=logger,
        )
    except Exception as bundle_error:
        logger.debug(
            "Could not capture QEMU crash bundle for %s: %s",
            reason,
            bundle_error,
        )


def _retire_failed_task_environment(
    env, active_environments, on_task_complete, context: str
) -> None:
    _close_watchdog(env, logger, context)
    if env in active_environments:
        active_environments.remove(env)
    if callable(on_task_complete):
        on_task_complete()


def _execute_task_with_watchdog(
    item,
    args,
    env,
    agent,
    shared_scores,
    example_result_dir,
    run_dir,
    run_instance_ids,
    worker_index,
    on_eval_start,
    on_task_requeue,
):
    """Run one task and return outcome flags after its watchdog lifecycle."""
    domain, example_id = item
    result: dict = {
        "env": None,
        "error": None,
        "interrupted": None,
        "timed_out": False,
        "non_gt_timed_out": False,
        "task_ok": None,
    }

    def _target():
        try:
            task_result = _process_single_task(
                item,
                args,
                env,
                agent,
                shared_scores,
                logger,
                example_result_dir=example_result_dir,
                run_instance_ids=run_instance_ids,
                on_post_task_start=on_eval_start,
            )
            # Older task runners return None on success; only explicit False
            # denotes a recorded non-retryable failure.
            result["task_ok"] = task_result is not False
            if result["task_ok"]:
                result["env"] = env
        except KeyboardInterrupt as e:
            result["interrupted"] = e
        except _GTTaskTimeout as e:
            result["timed_out"] = True
            result["error"] = e
        except InstanceFailedError as e:
            result["error"] = e
        except Exception as e:
            result["error"] = e

    if getattr(args, "gt_rollout", False):
        wall_limit = _gt_task_wall_limit_seconds(args)
        deadline = (
            time.monotonic() + wall_limit
            if wall_limit is not None and wall_limit > 0
            else None
        )
        for owner in (agent, env):
            try:
                setattr(owner, "_gt_task_deadline", deadline)
            except (AttributeError, TypeError):
                pass
        logger.info(
            "%s: running GT-rollout task %s/%s with owner-thread wall deadline %.0fs.",
            current_process().name,
            domain,
            example_id,
            wall_limit if wall_limit is not None else 0,
        )
        ownership_snapshot = _GTRolloutOwnershipSnapshot(
            run_dir,
            worker_index,
            env,
            agent,
            item,
        )
        ownership_snapshot.start()
        try:
            try:
                _run_gt_target_with_watchdog(_target, deadline_seconds=deadline)
            except _GTTaskTimeout as e:
                # A SIGALRM can arrive in the narrow owner-thread transition
                # after target() returns but before the watchdog marks that
                # return complete. Keep the timeout on the normal artifact /
                # invalidation path instead of escaping around _target.
                result["timed_out"] = True
                result["error"] = e
            except BaseException:
                _barrier_before_cleanup(
                    agent,
                    run_dir,
                    worker_index,
                    env,
                    "GT task interrupted with active candidate workers",
                    on_task_requeue,
                )
                raise
        finally:
            try:
                snapshot_stopped = ownership_snapshot.stop()
            except BaseException:
                if (
                    ownership_snapshot.thread is not None
                    and ownership_snapshot.thread.is_alive()
                ):
                    _abort_contaminated_worker(
                        run_dir,
                        worker_index,
                        env,
                        agent,
                        "GT ownership snapshot writer interrupted",
                        on_task_requeue,
                    )
                raise
            if not snapshot_stopped:
                _abort_contaminated_worker(
                    run_dir,
                    worker_index,
                    env,
                    agent,
                    "GT ownership snapshot writer did not stop",
                    on_task_requeue,
                )
            for owner in (agent, env):
                try:
                    if getattr(owner, "_gt_task_deadline", None) == deadline:
                        delattr(owner, "_gt_task_deadline")
                except (AttributeError, TypeError):
                    pass
    else:
        task_thread = threading.Thread(target=_target, daemon=True)
        task_thread.start()
        task_thread.join(timeout=_TASK_TIMEOUT)
        if task_thread.is_alive():
            logger.warning(
                "%s: task %s/%s timed out after %ds. Attempting best-effort "
                "env.close() before abandoning.",
                current_process().name,
                domain,
                example_id,
                _TASK_TIMEOUT,
            )
            result["non_gt_timed_out"] = True

    return result


def _run_task(
    item,
    args,
    env,
    agent,
    shared_scores,
    example_result_dir,
    run_dir,
    run_instance_ids,
    worker_index,
    active_environments,
    on_task_complete=None,
    on_task_requeue=None,
):
    """Execute one task. Returns env for next iteration (same env reused, None if VM died)."""
    domain, example_id = item

    _provider = getattr(args, "provider_name", "") or ""
    if run_dir:
        _write_worker_current_task(
            run_dir,
            worker_index,
            domain,
            example_id,
            phase="stepping",
            provider=_provider,
        )

    def _on_eval_start():
        if run_dir:
            _write_worker_current_task(
                run_dir,
                worker_index,
                domain,
                example_id,
                phase="evaluating",
                provider=_provider,
            )

    result = _execute_task_with_watchdog(
        item,
        args,
        env,
        agent,
        shared_scores,
        example_result_dir,
        run_dir,
        run_instance_ids,
        worker_index,
        _on_eval_start,
        on_task_requeue,
    )

    if result["non_gt_timed_out"]:
        _capture_qemu_crash_bundle(
            example_result_dir,
            RuntimeError(f"task timeout after {_TASK_TIMEOUT}"),
            "task timeout",
            env,
            agent,
            args,
        )
        _cleanup_agent_after_failure(
            args,
            agent,
            run_dir,
            worker_index,
            env,
            "task timeout",
            on_task_requeue,
        )
        _retire_failed_task_environment(
            env,
            active_environments,
            on_task_complete,
            f"{domain}/{example_id} (timeout)",
        )
        return None

    if result["timed_out"]:
        try:
            _record_task_wall_timeout(
                item,
                args,
                env,
                example_result_dir,
                logger,
                message=str(result["error"]) or "GT task wall-time deadline reached",
            )
        except Exception as record_error:
            logger.error(
                "%s: could not record GT timeout for %s/%s before cleanup: %s",
                current_process().name,
                domain,
                example_id,
                record_error,
            )
            # A timeout without its failure artifact is not a confirmed task
            # outcome. Cleanup is attempted only after the candidate barrier;
            # an active worker is requeued and the process is stopped instead.
            _cleanup_agent_after_failure(
                args,
                agent,
                run_dir,
                worker_index,
                env,
                "GT task wall-time timeout artifact recording failure",
                on_task_requeue,
            )
            raise WorkerCleanupError(
                f"worker-fatal: unable to record GT timeout for {domain}/{example_id}"
            ) from record_error
        _cleanup_agent_after_failure(
            args,
            agent,
            run_dir,
            worker_index,
            env,
            "GT task wall-time timeout",
            on_task_requeue,
        )
        logger.warning(
            "%s: task %s/%s exceeded wall deadline; environment will be replaced.",
            current_process().name,
            domain,
            example_id,
        )
        _retire_failed_task_environment(
            env,
            active_environments,
            on_task_complete,
            f"{domain}/{example_id} (GT timeout)",
        )
        return None

    if result["interrupted"] is not None:
        _capture_qemu_crash_bundle(
            example_result_dir,
            result["interrupted"],
            "task interrupt",
            env,
            agent,
            args,
        )
        _cleanup_agent_after_failure(
            args,
            agent,
            run_dir,
            worker_index,
            env,
            "task interrupt",
            on_task_requeue,
        )
        logger.info(
            "%s: task %s/%s interrupted during run shutdown: %s",
            current_process().name,
            domain,
            example_id,
            result["interrupted"],
        )
        _retire_failed_task_environment(
            env,
            active_environments,
            on_task_complete,
            f"{domain}/{example_id} (interrupt)",
        )
        return None

    if isinstance(result["error"], InstanceFailedError):
        _capture_qemu_crash_bundle(
            example_result_dir,
            result["error"],
            "task VM failure",
            env,
            agent,
            args,
        )
        _cleanup_agent_after_failure(
            args,
            agent,
            run_dir,
            worker_index,
            env,
            "task VM failure",
            on_task_requeue,
        )
        logger.warning(
            "%s: InstanceFailedError for %s/%s: %s. Creating fresh VM.",
            current_process().name,
            domain,
            example_id,
            result["error"],
        )
        _retire_failed_task_environment(
            env,
            active_environments,
            on_task_complete,
            f"{domain}/{example_id} (instance failed)",
        )
        return None

    if result["error"] is not None:
        _capture_qemu_crash_bundle(
            example_result_dir,
            result["error"],
            "task exception",
            env,
            agent,
            args,
        )
        _cleanup_agent_after_failure(
            args,
            agent,
            run_dir,
            worker_index,
            env,
            "task exception",
            on_task_requeue,
        )
        logger.warning(
            "%s: unexpected error for %s/%s: %s",
            current_process().name,
            domain,
            example_id,
            result["error"],
        )
        _retire_failed_task_environment(
            env,
            active_environments,
            on_task_complete,
            f"{domain}/{example_id} (task exception)",
        )
        return None

    # None preserves compatibility with older/test task runners that return
    # no value on success; explicit False marks a non-retryable failure.
    if result["task_ok"] is False:
        _capture_qemu_crash_bundle(
            example_result_dir,
            None,
            "non-retryable task failure",
            env,
            agent,
            args,
        )
        _cleanup_agent_after_failure(
            args,
            agent,
            run_dir,
            worker_index,
            env,
            "non-retryable task failure",
            on_task_requeue,
        )
        _retire_failed_task_environment(
            env,
            active_environments,
            on_task_complete,
            f"{domain}/{example_id} (task failure)",
        )
        return None

    if callable(on_task_complete):
        on_task_complete()
    return result["env"]


def _requeue_claimed_item_on_unwind(claim, worker_index: int) -> bool:
    if not claim.active:
        return True
    item = claim.item
    if not _run_callback_with_grace(
        lambda: claim.requeue_once(quiet=True),
        env_name="GT_ROLLOUT_REQUEUE_GRACE_SECONDS",
        default=_GT_ROLLOUT_REQUEUE_GRACE_DEFAULT_SECONDS,
        maximum=_GT_ROLLOUT_GRACE_MAX_SECONDS,
        thread_name=f"gt-requeue-unwind-{worker_index}",
    ):
        logger.critical(
            "%s: claimed task %s/%s remains unresolved because requeue failed during unwind.",
            current_process().name,
            item[0],
            item[1],
        )
        return False
    logger.critical(
        "%s: requeued claimed task %s/%s during worker unwind.",
        current_process().name,
        item[0],
        item[1],
    )
    claim.reset()
    return True


def _abort_worker_after_unwind(
    run_dir,
    worker_index: int,
    env,
    agent,
    claim,
    reason: str,
) -> None:
    if getattr(agent, "_gt_rollout_abort_started", False):
        return
    try:
        setattr(agent, "_gt_rollout_abort_started", True)
    except (AttributeError, TypeError):
        pass
    # The outer unwind normally requeues before reaching this barrier. A
    # final idempotent check covers signals raised before that transition.
    if claim.active and not claim.requeue_once(quiet=True):
        logger.critical(
            "%s: claimed task remains unresolved before contaminated-worker abort.",
            current_process().name,
        )
    _abort_gt_rollout_worker(run_dir, worker_index, env, agent, reason)


def _barrier_before_worker_cleanup(
    run_dir,
    worker_index: int,
    env,
    agent,
    claim,
    reason: str,
) -> None:
    """Never tear down a worker while candidate I/O can still run."""
    if getattr(agent, "_gt_rollout_abort_started", False):
        return
    cleanup_thread = getattr(agent, "_gt_rollout_cleanup_thread", None)
    if cleanup_thread is not None and cleanup_thread.is_alive():
        _abort_worker_after_unwind(
            run_dir,
            worker_index,
            env,
            agent,
            claim,
            reason,
        )
        return
    if _wait_for_gt_rollout_workers(agent):
        return
    # The normal unwind path attempts this before reaching cleanup. If it is
    # still active, make the one permitted return attempt here; an uncertain
    # result remains represented by the task marker for the supervisor rather
    # than being retried after process abort.
    _abort_worker_after_unwind(
        run_dir,
        worker_index,
        env,
        agent,
        claim,
        reason,
    )


def _prepare_task_environment(
    item,
    args,
    active_environments,
    run_instance_ids,
    run_dir,
    example_result_dir,
    worker_index: int,
    num_workers: int,
    port_offset_for_restart: int,
    provider_pool,
    claim,
    remaining_tasks,
    max_active_workers,
    agent,
):
    """Admit provider slot and create an environment for one claimed task."""
    domain, example_id = item
    task_deferred = False
    worker_should_exit = False
    task_skipped = False
    worker_should_return = False
    env = None
    env_create_retries = 0
    provider_wait_retries = 0

    while env is None:
        provider_lock = None
        if provider_pool is not None:
            task_requires_proxy = _task_requires_proxy(args, item)
            while provider_lock is None:
                provider_lock = _acquire_provider_for_task(
                    provider_pool,
                    args,
                    item,
                    worker_index,
                    num_workers,
                    port_offset_for_restart,
                )
                if provider_lock is not None:
                    break
                if provider_pool.launch_gate_saturated(
                    task_requires_proxy=task_requires_proxy,
                    current_server=_current_server_label(args),
                ):
                    logger.debug(
                        "%s: provider boot gate is full for %s/%s; "
                        "holding claimed task and waiting.",
                        current_process().name,
                        domain,
                        example_id,
                    )
                    if _should_exit_autoscaler(max_active_workers, worker_index, args):
                        if not claim.requeue_once():
                            raise WorkerCleanupError(
                                f"worker-fatal: unable to requeue {domain}/{example_id}"
                            )
                        claim.reset()
                        if run_dir:
                            _clear_worker_current_task(run_dir, worker_index)
                        worker_should_return = True
                        break
                    time.sleep(_PROVIDER_RETRY_DELAY_SECONDS)
                    continue

                provider_wait_retries += 1
                # A provider that never yields a slot used to be invisible:
                # this branch logged at DEBUG and slept, so a misconfigured or
                # unusable slot looked like a hang for hours. Escalate.
                if provider_wait_retries % _PROVIDER_WAIT_WARN_EVERY == 0:
                    waited_s = provider_wait_retries * _PROVIDER_RETRY_DELAY_SECONDS
                    try:
                        reason = provider_pool.describe_unavailability(
                            task_requires_proxy=task_requires_proxy,
                            current_server=_current_server_label(args),
                        )
                    except Exception as exc:  # diagnostics must never break the loop
                        reason = f"<could not describe: {exc}>"
                    logger.warning(
                        "%s: still waiting for a provider slot for %s/%s after %ds "
                        "(%s)",
                        current_process().name,
                        domain,
                        example_id,
                        waited_s,
                        reason,
                    )
                else:
                    logger.debug(
                        "%s: no provider slot available for %s/%s; "
                        "returning task to queue and waiting.",
                        current_process().name,
                        domain,
                        example_id,
                    )
                if not claim.requeue_once(quiet=True):
                    raise WorkerCleanupError(
                        f"worker-fatal: unable to requeue {domain}/{example_id}"
                    )
                claim.reset()
                if run_dir:
                    _clear_worker_current_task(run_dir, worker_index)
                time.sleep(_PROVIDER_RETRY_DELAY_SECONDS)
                task_deferred = True
                break
            if worker_should_return or task_deferred:
                break
            _worker_provider = getattr(args, "provider_name", "") or ""
            if run_dir:
                _write_worker_current_task(
                    run_dir,
                    worker_index,
                    domain,
                    example_id,
                    phase="preparing",
                    provider=_worker_provider,
                )

        if provider_pool is None and not _assigned_host_is_reachable(
            args, worker_index
        ):
            if provider_lock is not None:
                provider_lock.mark_failed()
            if not claim.requeue_once():
                raise WorkerCleanupError(
                    f"worker-fatal: unable to requeue {domain}/{example_id}"
                )
            claim.reset()
            if run_dir:
                _clear_worker_current_task(run_dir, worker_index)
            worker_should_exit = True
            break

        # If no more tasks remain in the shared queue after this claim, skip
        # the init snapshot savevm (~13s): loadvm reset will never be used.
        no_more_tasks = False
        if remaining_tasks is not None:
            try:
                no_more_tasks = remaining_tasks.value <= 0
            except Exception:
                no_more_tasks = False
        with _temporary_task_cpu_cores_override(
            args, item, getattr(args, "provider_name", "") or ""
        ):
            env = _try_create_env(
                args,
                active_environments,
                run_instance_ids,
                run_dir,
                save_init_snapshot=not no_more_tasks,
                provider_lock=provider_lock,
            )
        if env is not None:
            # Keep cleanup ownership discoverable to signal and finalizers even
            # when the task loop is interrupted.
            try:
                env._gt_rollout_agent = agent
            except Exception:
                pass
            break

        failure_payload = build_task_failure_payload(
            domain=domain,
            example_id=example_id,
            message=getattr(args, "_last_env_creation_error", "")
            or "environment creation failed",
            error_type=getattr(args, "_last_env_creation_error_type", ""),
            phase="vm_create",
            provider=getattr(args, "provider_name", "") or "",
            worker_index=worker_index,
        )
        retryable = _env_creation_failure_is_retryable(failure_payload)
        if retryable and env_create_retries < _MAX_ENV_CREATION_RETRIES:
            env_create_retries += 1
            logger.warning(
                "%s: failed to create env for %s/%s; "
                "retrying claimed task in %ss (%d/%d).",
                current_process().name,
                domain,
                example_id,
                _PROVIDER_RETRY_DELAY_SECONDS,
                env_create_retries,
                _MAX_ENV_CREATION_RETRIES,
            )
            time.sleep(_PROVIDER_RETRY_DELAY_SECONDS)
            continue

        try:
            write_task_failure(example_result_dir, failure_payload)
        except Exception:
            pass
        reason = (
            "env creation retry exhausted"
            if retryable
            else "non-retryable env creation failure"
        )
        logger.warning(
            "%s: %s for %s/%s; skipping task and keeping worker alive.",
            current_process().name,
            reason,
            domain,
            example_id,
        )
        if run_dir:
            _clear_worker_current_task(run_dir, worker_index)
        claim.mark_completed()
        claim.reset()
        task_skipped = True
        break

    return env, task_deferred, worker_should_exit, task_skipped, worker_should_return


def run_env_tasks_qwen(
    task_queue: Queue,
    args: argparse.Namespace,
    shared_scores: list,
    worker_index: int = 0,
    num_workers: int = 1,
    run_instance_ids=None,
    remaining_tasks=None,  # Manager Value proxy: skip init snapshot when this worker claimed the final queued task
    remaining_tasks_lock=None,  # Manager Lock proxy for safe decrement (ValueProxy has no get_lock())
    port_offset_for_restart: int = 0,
    max_active_workers=None,  # Manager Value proxy: vLLM autoscaler sets this; workers >= this value wait
):
    """Run tasks with vLLM planner (supports Qwen, OpenCUA, or any vLLM-served model).

    Each worker creates one VM, runs tasks sequentially, and creates a fresh VM
    when the current one fails (InstanceFailedError).

    When port_offset_for_restart > 0 (restarted process), Singularity uses a
    different port range to avoid conflict with ports still held by the dead process.
    """
    run_dir = getattr(args, "run_dir", None)
    configure_worker_qemu_logging(run_dir, worker_index)
    _ensure_prompts_log_path(args, worker_index=worker_index)
    set_prompt_screenshot_dedupe_enabled(getattr(args, "dedup_screenshots", True))

    provider_pool = _build_provider_pool(args, worker_index)

    if provider_pool is None:
        if not _preflight_check(args, worker_index):
            return

        # Setup after preflight — only if host is reachable. Dynamic provider
        # pools apply the selected slot immediately before VM creation.
        if getattr(args, "provider_name", None) == "singularity":
            _setup_singularity_worker_env(
                args, worker_index, num_workers, port_offset_for_restart
            )
    _setup_gt_rollout_env(args)

    active_environments = []
    env = None
    agent = None
    claim = _TaskClaim(task_queue, remaining_tasks, remaining_tasks_lock)

    shutdown_error = None
    vllm_ready = False

    try:
        agent = _create_agent(args, worker_index, num_workers)
        logger.info(f"Process {current_process().name} started.")
        if run_dir:
            _clear_worker_current_task(run_dir, worker_index)

        while True:
            if _should_exit_autoscaler(max_active_workers, worker_index, args):
                break

            if (
                provider_pool is None
                and env is None
                and not _assigned_host_is_reachable(args, worker_index)
            ):
                break

            item = _claim_next_task(
                task_queue,
                remaining_tasks,
                remaining_tasks_lock,
                claim=claim,
            )
            if item is None:
                break

            domain, example_id = item
            example_result_dir = _get_example_result_dir(args, domain, example_id)
            # Write task marker immediately after claiming so the monitor shows
            # the worker as active during VM creation (first task ~60s gap).
            _worker_provider = getattr(args, "provider_name", "") or ""
            if run_dir:
                _write_worker_current_task(
                    run_dir,
                    worker_index,
                    domain,
                    example_id,
                    phase="preparing",
                    provider=_worker_provider,
                )
            with _mirror_desktopenv_logs_to_runtime_log(example_result_dir):
                if env is None:
                    (
                        env,
                        task_deferred,
                        worker_should_exit,
                        task_skipped,
                        worker_should_return,
                    ) = _prepare_task_environment(
                        item,
                        args,
                        active_environments,
                        run_instance_ids,
                        run_dir,
                        example_result_dir,
                        worker_index,
                        num_workers,
                        port_offset_for_restart,
                        provider_pool,
                        claim,
                        remaining_tasks,
                        max_active_workers,
                        agent,
                    )
                    if worker_should_return:
                        return
                    if worker_should_exit:
                        break
                    if task_deferred or task_skipped:
                        continue

                # Write vm_host.txt as soon as env is ready so the monitor can
                # attribute this task to its host (avoids "unknown:N" while the
                # worker is claimed but _process_single_task hasn't run yet).
                try:
                    _ensure_result_dir(example_result_dir)
                    _write_task_vm_host(example_result_dir, env, args)
                except Exception:
                    pass

                # The first VM boots while vLLM may still be starting.
                if not vllm_ready:
                    _wait_for_vllm_in_worker(args, logger)
                    vllm_ready = True

                try:
                    env = _run_task(
                        item,
                        args,
                        env,
                        agent,
                        shared_scores,
                        example_result_dir,
                        run_dir,
                        run_instance_ids,
                        worker_index,
                        active_environments,
                        claim.mark_completed,
                        lambda: claim.requeue_once(quiet=True),
                    )
                    # Older test/task shims may not accept the completion
                    # callback. Keep compatibility while preserving callback
                    # ordering for production _run_task.
                    if claim.active:
                        claim.mark_completed()
                    claim.reset()
                    if run_dir:
                        # Exceptions and shutdowns leave the marker in place
                        # until the outer cleanup writes durable ownership.
                        _clear_worker_current_task(run_dir, worker_index)
                except BaseException:
                    # Preserve current-task ownership marker for every
                    # failure path; final cleanup owns its removal only after
                    # durable ownership is recorded.
                    raise

    except WorkerCleanupError as e:
        logger.critical(
            "%s: worker-fatal cleanup failure; stopping before claiming another task: %s",
            current_process().name,
            e,
        )
        raise
    except WorkerShutdown as e:
        shutdown_error = e
        logger.info(
            "%s: worker shutdown requested; final cleanup will run before "
            "propagating interruption: %s",
            current_process().name,
            e,
        )
    except SystemExit as e:
        logger.warning(
            "%s: SystemExit(%s) while worker task loop was unwinding; final cleanup will run.",
            current_process().name,
            e.code,
        )
        raise
    except Exception as e:
        _log_process_error(e, logger)
    finally:
        requeue_error = None
        try:
            # Keep claim recovery in the outer finally so BaseException paths
            # (WorkerShutdown, SystemExit, KeyboardInterrupt) cannot consume a
            # claimed task before its counter is restored.
            if not _requeue_claimed_item_on_unwind(claim, worker_index):
                requeue_error = WorkerCleanupError(
                    "worker-fatal: unable to requeue claimed task during worker unwind"
                )
        except BaseException as e:
            requeue_error = e
            logger.critical(
                "%s: failed to restore claimed task during worker unwind: %s",
                current_process().name,
                e,
            )
        try:
            _barrier_before_worker_cleanup(
                run_dir,
                worker_index,
                env,
                agent,
                claim,
                "worker shutdown with active GT-Rollout candidate workers",
            )
            _worker_cleanup(run_dir, worker_index, env, logger, agent=agent)
        except BaseException as cleanup_error:
            if requeue_error is not None:
                raise requeue_error from cleanup_error
            raise
        if requeue_error is not None:
            raise requeue_error
        if shutdown_error is not None:
            # A signal-driven shutdown is not a successful worker completion.
            # Keep the interruption visible to the supervisor after the claim
            # has been restored and final cleanup has completed.
            raise shutdown_error


# ---------------------------------------------------------------------------
# Helpers local to the main loop
# ---------------------------------------------------------------------------


def _create_agent(args: argparse.Namespace, worker_index: int, num_workers: int):
    """Instantiate the appropriate GTA1 agent variant."""
    agent_kwargs = dict(
        max_steps=args.max_steps,
        client_password=args.client_password,
        policy_model=args.planner_model,
        use_vllm_policy=args.use_vllm_planner,
        vllm_policy_base_url=args.vllm_planner_base_url,
        vllm_policy_api_key=args.vllm_planner_api_key,
        vllm_judge_base_url=args.vllm_judge_base_url,
        vllm_judge_api_key=args.vllm_judge_api_key,
        judge_model=args.judge_model,
        policy_jitter_seconds=args.planner_jitter_seconds,
        policy_worker_index=worker_index,
        policy_num_workers=num_workers,
        n_proposed_actions=args.n_proposed_actions,
        policy_single_call_k=args.planner_single_call_k,
        adaptive_policy=getattr(args, "adaptive_policy", False),
        thought_in_history=getattr(args, "thought_in_history", True),
        include_old_thought=getattr(args, "include_old_thought", False),
        num_recent_thoughts=getattr(args, "num_recent_thoughts", None),
        add_fail_done=getattr(args, "add_fail_done", False),
        preground_candidates=getattr(args, "preground_candidates", False),
        allow_answer=is_scienceboard(args),
        vannila=getattr(args, "vannila", False),
        use_webp=getattr(args, "webp", False),
        max_image_history_length=getattr(args, "max_image_history_length", 2),
        history_fold_size=getattr(args, "history_fold_size", 0),
        max_image_pixels=getattr(args, "max_image_pixels", None),
        max_image_history_pixels=getattr(args, "max_image_history_pixels", 2e5),
        adaptive_history_pixels=getattr(args, "adaptive_history_pixels", False),
        max_image_history_pixels_static=getattr(
            args, "max_image_history_pixels_static", None
        ),
        max_image_pixels_grounding=getattr(args, "max_image_pixels_grounding", None),
        zoom_in=getattr(args, "zoom_in", False),
        prompts_log_path=getattr(args, "prompts_log_path", None),
        debug_no_images=getattr(args, "debug_no_images", False),
        sampling_profile=getattr(args, "sampling_profile", None),
        judge_full_history=getattr(args, "judge_full_history", False),
        obs_caption=getattr(args, "obs_caption", False),
        dedup_screenshots=getattr(args, "dedup_screenshots", True),
    )

    if getattr(args, "gt_rollout", False):
        from mm_agents.gta1.gta1_agent_gt_rollout import GTA1AgentGTRollout

        agent = GTA1AgentGTRollout(
            reuse_allow_live_fallback=getattr(
                args, "reuse_actions_allow_live_fallback", False
            ),
            **agent_kwargs,
        )
        rollout_horizon = getattr(args, "rollout_horizon", 1) or 1
        if rollout_horizon > 1:
            agent._rollout_depth = rollout_horizon
            logger.info("GT-Rollout: multi-horizon horizon=%d", rollout_horizon)
        _env_fast = os.environ.get("GT_FAST_SCREENSHOT", "").strip().lower()
        fast_ss = (
            getattr(args, "fast_screenshot", True)
            if _env_fast == ""
            else _env_fast in ("1", "true", "yes")
        )
        agent._fast_screenshot = fast_ss
        agent._adaptive_settle_per_step = getattr(
            args, "adaptive_settle_per_step", True
        )
        logger.info(
            "Using GT-Rollout agent (real VM snapshots for next-state). fast_screenshot=%s adaptive_settle_per_step=%s",
            fast_ss,
            agent._adaptive_settle_per_step,
        )

    elif getattr(args, "rwom", False):
        agent = GTA1AgentRWoM(
            rwom_rollout_steps=getattr(args, "rollout_horizon", None), **agent_kwargs
        )
        logger.info("Using R-WoM agent (world-model rollouts + listwise ranking).")

    elif getattr(args, "webdreamer", False):
        from mm_agents.gta1.gta1_agent_webdreamer import GTA1AgentWebDreamer

        agent = GTA1AgentWebDreamer(
            horizon=getattr(args, "rollout_horizon", None),
            value_samples=getattr(args, "webdreamer_value_samples", None),
            **agent_kwargs,
        )
        logger.info(
            "Using WebDreamer agent (imagination + value scoring), H=%d, "
            "%d value samples per simulation.",
            agent.horizon,
            agent.value_samples,
        )

    else:
        agent = GTA1Agent(**agent_kwargs)

    return agent


def _claim_next_task(
    task_queue,
    remaining_tasks,
    remaining_tasks_lock,
    *,
    claim=None,
):
    """Try to claim the next task from the queue.

    Returns:
        (domain, example_id) tuple on success.
        None if the queue is exhausted (worker should exit).
    """
    try:
        with _shutdown_signals_blocked_for_claim():
            item = task_queue.get(timeout=TASK_QUEUE_TIMEOUT)
            if claim is not None:
                # Arm local ownership before touching shared accounting. The
                # mask also closes the dequeue->arm signal window.
                claim.arm(item)
            if remaining_tasks is not None and remaining_tasks_lock is not None:
                with remaining_tasks_lock:
                    remaining_tasks.value -= 1
            return item
    except WorkerCleanupError:
        raise
    except Empty:
        logger.info(
            "%s: task queue empty; exiting worker.",
            current_process().name,
        )
        return None
    except Exception as e:
        if claim is not None and claim.active:
            raise WorkerCleanupError(
                "worker-fatal: task claim accounting failed; claim retained"
            ) from e
        logger.warning(
            "%s: task_queue.get failed; exiting worker: %s",
            current_process().name,
            e,
        )
        return None
