"""Signal handling, process cleanup, and AWS teardown for multi-env runs."""

from __future__ import annotations

import json
import logging
import os
import signal as sig
import sys
import time

from gta1.aws_utils import _skip_aws_termination, terminate_aws_instance_ids

logger = logging.getLogger(__name__)

# Constants
PROCESS_TERMINATION_WAIT = 1
DEFAULT_WORKER_CLEANUP_GRACE_SECONDS = 120


# ---------------------------------------------------------------------------
# Mutable global state shared between signal_handler, test(), and __main__
# ---------------------------------------------------------------------------
active_environments: list = []
processes: list = []
is_terminating: bool = False
run_instance_ids_collected: list = []
current_run_dir: str | None = None
termination_signal: int | None = None


class RunInterruptedError(KeyboardInterrupt):
    """Raised when in-flight task work observes run shutdown."""


def is_shutdown_requested() -> bool:
    """Return True once the process has begun signal-driven shutdown."""
    return is_terminating


def raise_if_shutdown_requested(context: str = "") -> None:
    """Abort in-flight work without recording it as a task/VM failure."""
    if not is_shutdown_requested():
        return
    detail = f" during {context}" if context else ""
    sig_detail = f" (signal {termination_signal})" if termination_signal else ""
    raise RunInterruptedError(f"Run interrupted{sig_detail}{detail}")


def _worker_cleanup_grace_seconds() -> float:
    """Return parent grace long enough for marker/snapshot teardown to finish."""
    raw = os.environ.get(
        "OSWORLD_WORKER_CLEANUP_GRACE_SECONDS",
        str(DEFAULT_WORKER_CLEANUP_GRACE_SECONDS),
    )
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return float(DEFAULT_WORKER_CLEANUP_GRACE_SECONDS)


def _process_alive(process) -> bool:
    try:
        return bool(process.is_alive())
    except Exception:
        return True


def terminate_processes_with_grace(
    procs: list,
    *,
    reason: str = "shutdown",
    grace_seconds: float | None = None,
) -> list:
    """Terminate workers, then force-kill only after cleanup grace expires."""
    grace = (
        _worker_cleanup_grace_seconds()
        if grace_seconds is None
        else max(0.0, float(grace_seconds))
    )
    alive = [process for process in procs if _process_alive(process)]
    for process in alive:
        try:
            logger.info(
                "Terminating process %s for %s; allowing %.1fs cleanup grace...",
                getattr(process, "name", "?"),
                reason,
                grace,
            )
            process.terminate()
        except Exception as exc:
            logger.error(
                "Error terminating process %s: %s",
                getattr(process, "name", "?"),
                exc,
            )

    deadline = time.monotonic() + grace
    while True:
        alive = [process for process in procs if _process_alive(process)]
        if not alive or time.monotonic() >= deadline:
            break
        remaining = max(0.01, deadline - time.monotonic())
        for process in alive:
            try:
                process.join(timeout=min(0.5, remaining))
            except Exception:
                pass
        if time.monotonic() < deadline:
            time.sleep(min(0.2, max(0.01, deadline - time.monotonic())))

    alive = [process for process in procs if _process_alive(process)]
    for process in alive:
        try:
            logger.critical(
                "Process %s exceeded cleanup grace; force killing. "
                "Durable marker/reaper recovery remains required.",
                getattr(process, "name", "?"),
            )
            kill = getattr(process, "kill", None)
            if callable(kill):
                kill()
            else:
                os.kill(process.pid, sig.SIGKILL)
        except Exception as exc:
            logger.error(
                "Error force killing process %s: %s",
                getattr(process, "name", "?"),
                exc,
            )
    return [process for process in procs if _process_alive(process)]


def _reap_cleanup_markers(
    run_dir: str | None, context: str, session_id: str | None = None
) -> dict:
    """Invoke production marker reaper without importing it at module load."""
    if not run_dir:
        return {"found": 0, "reaped": 0, "failed": []}
    if session_id is None:
        session_id = (os.environ.get("OSWORLD_RUN_SESSION_ID") or "").strip() or None
    try:
        from gta1.worker_helpers import reap_cleanup_markers

        result = reap_cleanup_markers(
            run_dir,
            logger=logger,
            context=context,
            session_id=session_id,
        )
        if result.get("failed"):
            logger.critical(
                "UNRESOLVED GT-ROLLOUT CLEANUP: marker reaper left ownership "
                "unresolved: %s",
                "; ".join(result["failed"]),
            )
        return result
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        logger.critical(
            "UNRESOLVED GT-ROLLOUT CLEANUP: marker reaper unavailable: %s",
            exc,
            exc_info=True,
        )
        return {"found": 0, "reaped": 0, "failed": [repr(exc)]}


def aws_cleanup(
    provider_name: str, region: str, instance_ids: list, label: str = ""
) -> None:
    """Terminate AWS instances if applicable."""
    if provider_name != "aws":
        return
    if _skip_aws_termination(provider_name):
        logger.info("Debug mode: skipping %sAWS instance termination.", label)
        return
    if instance_ids:
        logger.info(
            "Running %sAWS cleanup: terminating %d instance(s) from this run...",
            label,
            len(instance_ids),
        )
        terminate_aws_instance_ids(region, instance_ids)
    else:
        logger.info("%sAWS cleanup: no instance IDs collected from this run.", label)


def _record_session_end(run_dir: str | None) -> None:
    """Best-effort write of session end timestamp into sessions.jsonl."""
    if not run_dir:
        return
    try:
        from gta1.session_cleanup import close_open_session

        session_id = (os.environ.get("OSWORLD_RUN_SESSION_ID") or "").strip()
        if close_open_session(run_dir, session_id=session_id):
            logger.info("Session end recorded in signal handler.")
    except Exception as e:
        logger.warning("Could not write session end in signal handler: %s", e)


def signal_handler(signum, frame):
    """Handle termination signals (SIGINT, SIGTERM) to gracefully shutdown environments."""
    global is_terminating, termination_signal

    if is_terminating:
        return
    is_terminating = True
    termination_signal = signum

    from multiprocessing import current_process

    proc_name = current_process().name
    logger.info(
        "Received signal %s in process %s. Gracefully shutting down...",
        signum,
        proc_name,
    )

    # Worker processes must not inspect the parent's process list
    if proc_name != "MainProcess":
        for env in active_environments:
            try:
                logger.info("[%s] Closing environment...", proc_name)
                env.close()
                logger.info("[%s] Environment closed successfully", proc_name)
            except Exception as e:
                logger.error("[%s] Error closing environment: %s", proc_name, e)
        logger.info("[%s] Worker shutdown complete. Exiting.", proc_name)
        raise SystemExit(128 + int(signum))

    # Record session end early — before the interrupted exit, which may be
    # followed by a SIGKILL from OOM/scheduler.
    _record_session_end(current_run_dir)

    # Preserve worker_*_task.json as SIGKILL-before-marker fallback evidence.
    # A surviving task marker means queue ownership is unknown and must keep
    # the interrupted run failed closed until an operator/resumer handles it.

    # Write instance IDs to file before shutdown
    try:
        if current_run_dir and run_instance_ids_collected:
            instance_ids_file = os.path.join(current_run_dir, "instance_ids.txt")
            with open(instance_ids_file, "w", encoding="utf-8") as f:
                f.write("\n".join(run_instance_ids_collected))
            logger.info("Wrote instance IDs to %s before shutdown", instance_ids_file)
    except Exception:
        pass

    # Close all registered environments in the main process
    for env in active_environments:
        try:
            logger.info("Closing environment...")
            env.close()
            logger.info("Environment closed successfully")
        except Exception as e:
            logger.error("Error closing environment: %s", e)

    # Give worker-owned snapshot/marker/reap cleanup enough time before any
    # SIGKILL. Remaining ownership is recovered below after workers exit.
    terminate_processes_with_grace(processes, reason="parent signal")
    marker_result = _reap_cleanup_markers(
        current_run_dir,
        "parent signal cleanup",
    )

    logger.info("Shutdown complete; interrupted run remains failed closed.")
    if marker_result.get("failed"):
        logger.critical(
            "Unresolved cleanup markers remain after parent signal: %s",
            "; ".join(marker_result["failed"]),
        )
    raise SystemExit(128 + int(signum))


def terminate_processes_on_error(procs: list) -> None:
    """Terminate all alive processes (used on unexpected errors)."""
    for p in procs:
        if p.is_alive():
            try:
                logger.info("Terminating process %s due to error...", p.name)
                p.terminate()
            except Exception as e:
                logger.error("Error terminating process %s: %s", p.name, e)


def backfill_vllm_server_info(args, path_to_args: str, captures: dict) -> None:
    """Re-capture vLLM server info at run end and add the services missing
    from the launch capture to args and args.json. With
    GTA1_VLLM_WAIT_IN_WORKERS the servers may still load at launch, so that
    capture can be empty or hold only the servers that were up."""
    for key, capture in captures.items():
        try:
            existing = getattr(args, key, None) or {}
            merged = {**(capture(args) or {}), **existing}
            added = sorted(merged.keys() - existing.keys())
            if not added:
                continue
            setattr(args, key, merged)
            with open(path_to_args, "r", encoding="utf-8") as f:
                saved = json.load(f)
            saved[key] = merged
            with open(path_to_args, "w", encoding="utf-8") as f:
                json.dump(saved, f, indent=4)
            logger.info("Backfilled %s into args.json at run end: %s", key, added)
        except Exception as e:
            logger.warning("Could not backfill %s at run end: %s", key, e)


def final_cleanup(
    args,
    run_dir: str,
    path_to_args: str,
    session_start: float,
) -> None:
    """Final cleanup: session end, vLLM stats, environments, processes, AWS."""
    logger.info("Main process final cleanup...")
    cleanup_error = None

    # Record session end (may already be written by signal_handler; overwrites with
    # a slightly later timestamp which is fine — reflects actual cleanup completion).
    _record_session_end(run_dir)

    try:
        from gta1.vllm_utils import (
            capture_vllm_commands_for_run as _capture_vllm_commands_for_run,
            capture_vllm_full_configs as _capture_vllm_full_configs,
            snapshot_vllm_engine_stats as _snapshot_vllm_engine_stats,
        )

        # Snapshot vLLM engine stats
        try:
            snapshot = _snapshot_vllm_engine_stats(args, run_dir)
            if snapshot:
                logger.info(
                    "Saved vLLM engine stats snapshot to %s/vllm_stats.json (%d services)",
                    run_dir,
                    len(snapshot),
                )
        except Exception as e:
            logger.warning("Could not save vLLM stats snapshot: %s", e)

        backfill_vllm_server_info(
            args,
            path_to_args,
            {
                "vllm_server_configs": _capture_vllm_full_configs,
                "vllm_server_commands": _capture_vllm_commands_for_run,
            },
        )
    except BaseException as e:
        # Stats/import failure must not skip worker termination or marker
        # recovery. Preserve it and report it after every teardown attempt.
        cleanup_error = e
        logger.error("Could not initialize vLLM final cleanup: %s", e)

    # Close environments
    for env in active_environments:
        if env is not None:
            try:
                logger.info("Closing environment in final cleanup...")
                env.close()
                logger.info("Environment closed successfully in final cleanup")
            except BaseException as e:
                logger.error("Error during final environment cleanup: %s", e)
                cleanup_error = cleanup_error or e

    # Terminate workers with cleanup-compatible grace, then recover markers
    # only after workers have exited or been force-killed.
    try:
        remaining_workers = terminate_processes_with_grace(
            processes, reason="final cleanup"
        )
        if remaining_workers:
            cleanup_error = cleanup_error or RuntimeError(
                "UNRESOLVED GT-ROLLOUT CLEANUP: worker processes remain alive "
                "after cleanup grace"
            )
    except BaseException as e:
        logger.error("Worker termination during final cleanup failed: %s", e)
        cleanup_error = cleanup_error or e

    try:
        marker_result = _reap_cleanup_markers(run_dir, "final cleanup")
    except BaseException as e:
        logger.critical("Final cleanup marker reaping was interrupted: %s", e)
        cleanup_error = cleanup_error or e
        marker_result = {"found": 0, "reaped": 0, "failed": [repr(e)]}
    if marker_result.get("failed"):
        cleanup_error = cleanup_error or RuntimeError(
            "UNRESOLVED GT-ROLLOUT CLEANUP: marker reaping failed: "
            + "; ".join(marker_result["failed"])
        )

    # Final AWS cleanup
    try:
        aws_cleanup(
            args.provider_name, args.region, run_instance_ids_collected, "final "
        )
    except NameError:
        logger.debug("args or run_instance_ids_collected not available for AWS cleanup")
    except BaseException as e:
        logger.error("Error during final AWS cleanup: %s", e)
        cleanup_error = cleanup_error or e
    if cleanup_error is not None:
        raise cleanup_error
