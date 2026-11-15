"""Single-task execution logic: RAG loading, error handling, and task processing."""

from __future__ import annotations

import argparse
import json
import logging
import os
import requests
import sys
import time
from typing import Tuple
from multiprocessing import current_process

from desktop_env.desktop_env import DesktopEnv
from mm_agents.gta1.utils.errors import (
    PolicyCandidateBatchExhaustedError,
    VLLMUnavailableError,
)
from osworld_runner import run_single_example
from osworld_runner.diagnostics import _probe_host_pressure
from osworld_runner.errors import TaskWallTimeLimitExceeded
from osworld_runner.recording import _best_effort_save_recording
from osworld_runner.trajectory import _next_traj_step_num, write_monitor_status_snapshot
from gta1.aws_utils import InstanceFailedError
from gta1.failure_categories import build_task_failure_payload, write_task_failure
from gta1.lifecycle import raise_if_shutdown_requested
from desktop_env.qemu_crash_logging import (
    qemu_monitor_unreachable,
    write_qemu_crash_bundle,
)
from gta1.rag_utils import REPO_ROOT as RAG_REPO_ROOT, build_interleaved_rag_parts
from gta1.run_setup import tutorial_source_type_from_args

from gta1.worker_helpers import (
    _get_combined_model_name,
    _get_example_result_dir,
    _format_traj_error,
    _load_task_example,
    _save_vnc_url,
    _ensure_result_dir,
)

logger = logging.getLogger("desktopenv.worker")


def _task_metadata_row(args, instruction=None, recording_start_time=None) -> dict:
    return {
        "recording_start_time": recording_start_time,
        "instruction": instruction,
        "tutorial_source_type": tutorial_source_type_from_args(args),
    }


def _write_task_metadata_if_missing(
    traj_path: str,
    args,
    *,
    instruction=None,
    recording_start_time=None,
) -> None:
    if os.path.exists(traj_path) and os.path.getsize(traj_path) > 0:
        return
    with open(traj_path, "a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                _task_metadata_row(
                    args,
                    instruction=instruction,
                    recording_start_time=recording_start_time,
                ),
                ensure_ascii=False,
            )
            + "\n"
        )


def _get_reuse_actions_exhausted_error_class():
    from mm_agents.gta1.gta1_agent_gt_rollout import ReuseActionsExhaustedError

    return ReuseActionsExhaustedError


def _is_loaded_exception(e, module_name: str, class_name: str) -> bool:
    cls = type(e)
    if cls.__module__ == module_name and cls.__name__ == class_name:
        return True
    module = sys.modules.get(module_name)
    expected_cls = getattr(module, class_name, None) if module is not None else None
    return expected_cls is not None and isinstance(e, expected_cls)


def _is_reuse_actions_exhausted(e) -> bool:
    return _is_loaded_exception(
        e,
        "mm_agents.gta1.gta1_agent_gt_rollout",
        "ReuseActionsExhaustedError",
    )


def _invalidate_agent_warm_pool(agent, reason: str) -> None:
    invalidate = getattr(agent, "invalidate_warm_pool", None)
    if callable(invalidate):
        invalidate(reason)


def _is_gt_state1_mismatch(e) -> bool:
    return _is_loaded_exception(
        e,
        "mm_agents.gta1.gt_rollout.state_checks",
        "GTState1MismatchError",
    )


# ---------------------------------------------------------------------------
# Action reuse from a previous run
# ---------------------------------------------------------------------------


def _load_reuse_data(
    agent, args, reuse_run_id, domain, example_id, combined_model_name
):
    """Load previous run's traj.jsonl and pass to agent for action reuse."""
    if hasattr(agent, "set_reuse_step_data"):
        agent.set_reuse_step_data(None)

    reuse_dir = os.path.join(
        args.result_dir,
        args.action_space,
        args.observation_type,
        combined_model_name,
        reuse_run_id,
        domain,
        example_id,
    )
    traj_path = os.path.join(reuse_dir, "traj.jsonl")
    allow_live_fallback = bool(
        getattr(args, "reuse_actions_allow_live_fallback", False)
    )
    if not os.path.isfile(traj_path):
        msg = f"Reuse: traj.jsonl not found at {traj_path}"
        if allow_live_fallback:
            logger.warning("%s, running without reuse", msg)
            return
        raise _get_reuse_actions_exhausted_error_class()(msg)

    steps = []
    with open(traj_path) as f:
        for line in f:
            entry = json.loads(line)
            if "proposed_actions" in entry:
                steps.append(entry)

    if steps:
        agent.set_reuse_step_data(steps)
        logger.info("Reuse: loaded %d steps from %s", len(steps), traj_path)
    else:
        msg = f"Reuse: no step data found in {traj_path}"
        if allow_live_fallback:
            logger.warning("%s, running without reuse", msg)
            return
        raise _get_reuse_actions_exhausted_error_class()(msg)


# ---------------------------------------------------------------------------
# RAG loading
# ---------------------------------------------------------------------------


def _load_rag_for_task(
    args: argparse.Namespace,
    task_item: Tuple[str, str],
    logger: logging.Logger,
) -> dict:
    """Load RAG tutorial context for a task.

    Returns a dict with keys: judge_rag_context, judge_rag_image_paths,
    judge_rag_parts, policy_rag_context, policy_rag_image_paths, policy_rag_parts.
    All values default to None.
    """
    result = dict(
        judge_rag_context=None,
        judge_rag_image_paths=None,
        judge_rag_parts=None,
        policy_rag_context=None,
        policy_rag_image_paths=None,
        policy_rag_parts=None,
    )
    need_rag = (
        getattr(args, "rag_policy", False)
        or getattr(args, "rag_judge", False)
        or (
            getattr(args, "rwom", False)
            and not getattr(args, "vanilla_policy_judge", False)
        )
    )
    if not need_rag:
        return result

    domain, example_id = task_item
    retrieved_entry = getattr(args, "retrieved_context_lookup", {}).get(
        (domain, example_id)
    )
    entry = getattr(args, "tutorial_lookup", {}).get((domain, example_id))

    def _assign(context=None, image_paths=None, parts=None):
        if getattr(args, "rag_policy", False):
            result["policy_rag_context"] = context
            result["policy_rag_image_paths"] = image_paths
            result["policy_rag_parts"] = parts
        if getattr(args, "rag_judge", False) or getattr(args, "rwom", False):
            result["judge_rag_context"] = context
            result["judge_rag_image_paths"] = image_paths
            result["judge_rag_parts"] = parts

    if isinstance(retrieved_entry, dict):
        context = retrieved_entry.get("context")
        if isinstance(context, str) and context.strip():
            _assign(
                context=context,
                image_paths=retrieved_entry.get("image_paths") or [],
            )
            return result

    if isinstance(entry, dict):
        md_path = entry.get("md_path")
        if md_path and os.path.isfile(md_path):
            try:
                with open(md_path, "r", encoding="utf-8", errors="replace") as f:
                    md_text = f.read()
                task_dir = os.path.dirname(md_path)
                images_json = os.path.join(task_dir, "images.json")
                repo_root = RAG_REPO_ROOT
                interleaved = None
                if repo_root and os.path.isdir(repo_root):
                    interleaved = build_interleaved_rag_parts(
                        md_text,
                        images_json,
                        repo_root,
                        task_dir=task_dir,
                    )
                if interleaved:
                    _assign(parts=interleaved)
                else:
                    _assign(
                        context=md_text,
                        image_paths=entry.get("image_paths") or [],
                    )
            except Exception as e:
                logger.warning(
                    "Could not read tutorial for %s/%s: %s", domain, example_id, e
                )
    elif isinstance(entry, str) and os.path.isfile(entry):
        try:
            with open(entry, "r", encoding="utf-8", errors="replace") as f:
                _assign(context=f.read())
        except Exception as e:
            logger.warning(
                "Could not read tutorial for %s/%s: %s", domain, example_id, e
            )

    return result


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


def _get_gt_state0_mismatch_traj_fields(exc: Exception) -> dict:
    """Extract monitor fields from a GT state-0 mismatch exception."""
    out = {}
    for key in (
        "gt_state0_mismatch_context",
        "gt_state0_mismatch_candidate_idx",
        "gt_state0_mismatch_obs_hash",
        "gt_state0_mismatch_live_hash",
        "gt_state0_mismatch_obs_capture_file",
        "gt_state0_mismatch_live_capture_file",
        "gt_state0_mismatch_live_capture_label",
    ):
        value = getattr(exc, key, None)
        if value is not None:
            out[key] = value
    return out


def _get_gt_state1_mismatch_traj_fields(exc: Exception) -> dict:
    """Extract monitor fields from a GT state-1 mismatch exception."""
    out = {}
    for key in (
        "gt_state1_mismatch_selected_idx",
        "gt_state1_mismatch_rollout_hash",
        "gt_state1_mismatch_live_hash",
        "gt_state1_mismatch_recheck_s",
        "gt_state1_mismatch_rollout_capture_file",
        "gt_state1_mismatch_live_capture_file",
    ):
        value = getattr(exc, key, None)
        if value is not None:
            out[key] = value
    return out


def _handle_task_error(
    e: Exception,
    env: DesktopEnv,
    args: argparse.Namespace,
    domain: str,
    example_id: str,
    example_result_dir: str,
    logger: logging.Logger,
    instruction: str | None = None,
    agent=None,
) -> None:
    """Handle an exception during task execution: save artifacts, log, and re-raise.

    Returns None for non-retryable errors (e.g. Google 2FA).
    Raises InstanceFailedError for VM-level failures that warrant a fresh VM.
    """
    raise_if_shutdown_requested(f"{domain}/{example_id} task error handling")

    # Capture before warm-pool invalidation or VM teardown can erase process
    # identity, stderr, and snapshot state. Diagnostics are always best effort.
    try:
        write_qemu_crash_bundle(
            example_result_dir,
            e,
            env=env,
            agent=agent,
            args=args,
            logger=logger,
        )
    except Exception as bundle_error:
        logger.debug("Could not capture QEMU crash bundle: %s", bundle_error)

    import traceback

    error_msg = f"Exception in {current_process().name} {domain}/{example_id}: {e}"
    logger.error(error_msg)
    logger.error(traceback.format_exc())

    # Save VNC URL for monitor
    try:
        _save_vnc_url(env, example_result_dir, append_to_runtime_log=True)
    except Exception as vnc_e:
        logger.debug("Could not write VNC URL on error: %s", vnc_e)

    # Download setup failure recording
    if "setup" in str(e).lower() or "Setup step" in str(e):
        try:
            server_port = getattr(env, "server_port", 5000)
            r = requests.get(
                f"http://{env.vm_ip}:{server_port}/setup/setup_failure_recording",
                timeout=30,
            )
            if r.status_code == 200 and r.content:
                out_path = os.path.join(
                    example_result_dir, "setup_failure_recording.mp4"
                )
                with open(out_path, "wb") as f:
                    f.write(r.content)
                logger.info(
                    "Saved setup failure recording to %s (visible in monitor)",
                    out_path,
                )
        except Exception as dl_e:
            logger.debug("Could not download setup failure recording: %s", dl_e)

    # End recording. Use the shared helper so disabled/missing recordings leave a
    # monitor-visible note instead of a silent 404 on the task page.
    _best_effort_save_recording(env, example_result_dir)

    # Append error entry to traj so successful steps remain visible in monitor.
    # _format_traj_error adds: exception class, cause chain, socket-error hint,
    # and a qemu-alive probe (for broken-pipe/conn-reset), then the vm_summary.
    traj_path = os.path.join(example_result_dir, "traj.jsonl")
    recording_start_time = getattr(
        getattr(env, "setup_controller", None), "recording_start_time", None
    )
    _write_task_metadata_if_missing(
        traj_path,
        args,
        instruction=instruction,
        recording_start_time=recording_start_time,
    )
    step_num = _next_traj_step_num(traj_path)
    error_msg_traj = f"{domain}/{example_id} - {_format_traj_error(e, env, args)}"
    traj_entry = {
        "Error": error_msg_traj,
        "step_num": step_num,
    }
    traj_entry.update(_get_gt_state0_mismatch_traj_fields(e))
    traj_entry.update(_get_gt_state1_mismatch_traj_fields(e))

    # Capture obs screenshot so the error step renders like normal steps in monitor.
    # Skip it when QEMU's monitor is dead: _get_obs then burns minutes in
    # screendump/HTTP retries before failing, and the VM is replaced anyway.
    if qemu_monitor_unreachable(e):
        logger.warning("QMP monitor unreachable; skipping error-step screenshot")
    else:
        try:
            import datetime as _dt

            action_ts = _dt.datetime.now().strftime("%Y%m%d@%H%M%S")
            obs = env._get_obs()
            raw_screenshot = obs.get("screenshot") if isinstance(obs, dict) else None
            if raw_screenshot:
                screenshot_name = f"step_{step_num}_{action_ts}.png"
                with open(os.path.join(example_result_dir, screenshot_name), "wb") as sf:
                    sf.write(raw_screenshot)
                traj_entry["screenshot_file"] = screenshot_name
                traj_entry["action_timestamp"] = action_ts
        except Exception as ss_e:
            logger.debug("Could not capture error-step screenshot: %s", ss_e)

    # Attach proposed actions / response from the predict step if available
    # (set by gta1_agent.predict when an error interrupts the step loop)
    step_ctx = getattr(e, "_predict_step_context", None)
    if step_ctx:
        if step_ctx.get("proposed_actions"):
            traj_entry["proposed_actions"] = step_ctx["proposed_actions"]
            traj_entry["num_proposed_actions"] = len(step_ctx["proposed_actions"])
        if step_ctx.get("response"):
            traj_entry["response"] = step_ctx["response"]
        if step_ctx.get("raw_policy_responses"):
            traj_entry["raw_policy_responses"] = step_ctx["raw_policy_responses"]
        if step_ctx.get("single_call_k_retry_actions") is not None:
            traj_entry["single_call_k_retry_actions"] = step_ctx[
                "single_call_k_retry_actions"
            ]
        if step_ctx.get("policy_error_messages"):
            traj_entry["policy_error_messages"] = step_ctx["policy_error_messages"]

    with open(traj_path, "a") as f:
        f.write(json.dumps(traj_entry) + "\n")
    write_monitor_status_snapshot(traj_path, traj_entry)

    try:
        write_task_failure(
            example_result_dir,
            build_task_failure_payload(
                domain=domain,
                example_id=example_id,
                message=str(e),
                error_type=e.__class__.__name__,
                phase="task_error",
                provider=getattr(args, "provider_name", "") or "",
            ),
        )
    except Exception as failure_sidecar_error:
        logger.debug("Could not write task failure sidecar: %s", failure_sidecar_error)

    # Non-retryable errors: retrying on a fresh VM won't help
    err_str = str(e)
    if isinstance(e, TaskWallTimeLimitExceeded):
        logger.info(
            "Task wall-time limit exceeded — returning task failure so worker "
            "tears down this VM before the next task."
        )
        return
    if "VM unreachable before evaluation" in err_str:
        logger.info(
            "VM unreachable before evaluation — all actions completed but VM died during "
            "post-task evaluation; skipping fresh-VM retry. "
            "Task is marked ERROR via traj.jsonl."
        )
        return
    if (
        "2FA" in err_str
        or "Google" in err_str
        and "login" in err_str.lower()
        or "CALL_HUMAN" in err_str
    ):
        logger.info(
            "Non-retryable error (%s) — skipping VM-replace retry. "
            "Task is marked ERROR via traj.jsonl.",
            err_str[:120],
        )
        return
    if _is_reuse_actions_exhausted(e):
        logger.info(
            "Reuse-only task exhausted cached actions — skipping VM-replace retry. "
            "Task is marked ERROR via traj.jsonl."
        )
        return
    if _is_gt_state1_mismatch(e):
        logger.info(
            "STATE1 MISMATCH — VM drifted from rollout prediction; skipping VM-replace retry. "
            "Task is marked ERROR via traj.jsonl."
        )
        return
    if isinstance(e, PolicyCandidateBatchExhaustedError):
        logger.info(
            "Policy candidate batches exhausted — skipping VM-replace retry. "
            "Task is marked ERROR via traj.jsonl."
        )
        return
    if isinstance(e, VLLMUnavailableError):
        logger.info(
            "vLLM backend unavailable after retry timeout — skipping VM-replace retry. "
            "Task is marked ERROR via traj.jsonl."
        )
        return
    # Host pressure snapshot before VM teardown — helps diagnose
    # whether the failure correlated with RAM/CPU/disk contention.
    try:
        _probe_host_pressure(env)
    except Exception as hp_e:
        logger.debug("Host pressure probe at task error failed: %s", hp_e)

    raise InstanceFailedError(error_msg) from e


def _record_task_wall_timeout(
    task_item: Tuple[str, str],
    args: argparse.Namespace,
    env: DesktopEnv,
    example_result_dir: str,
    logger: logging.Logger,
    *,
    message: str | None = None,
) -> None:
    """Record an owner-watchdog timeout before the worker destroys the VM.

    The outer GT watchdog interrupts the owner around the whole task runner,
    so it cannot rely on _process_single_task's ordinary Exception handler.
    Re-enter the same artifact/error path explicitly; TaskWallTimeLimitExceeded
    is non-retryable there and therefore does not trigger post-task evaluation.
    """
    domain, example_id = task_item
    example = _load_task_example(args, task_item)
    _ensure_result_dir(example_result_dir)
    _handle_task_error(
        TaskWallTimeLimitExceeded(
            message or f"Task wall-time limit exceeded for {domain}/{example_id}"
        ),
        env,
        args,
        domain,
        example_id,
        example_result_dir,
        logger,
        instruction=example.get("instruction") if isinstance(example, dict) else None,
        agent=None,
    )


# ---------------------------------------------------------------------------
# Single-task processing
# ---------------------------------------------------------------------------


def _run_gta1_task(
    agent,
    env: DesktopEnv,
    example: dict,
    args: argparse.Namespace,
    task_item: Tuple[str, str],
    example_result_dir: str,
    shared_scores: list,
    logger: logging.Logger,
    on_post_task_start=None,
) -> None:
    """Execute a task using the GTA1 agent (works for both o3 and Qwen planners)."""
    rag = _load_rag_for_task(args, task_item, logger)

    # zoom_in: --zoom_in enables ReGround 2-pass grounding for all tasks
    if hasattr(agent, "llm_client"):
        agent.llm_client.zoom_in = getattr(args, "zoom_in", False)

    # Load reuse data from previous run if --reuse_actions_from is set
    reuse_run_id = getattr(args, "reuse_actions_from", None)
    if reuse_run_id and hasattr(agent, "set_reuse_step_data"):
        domain, example_id = task_item
        combined_model_name = _get_combined_model_name(args)
        _load_reuse_data(
            agent, args, reuse_run_id, domain, example_id, combined_model_name
        )

    # ScienceBoard tasks carry their own per-task step budget ("steps" in the
    # task JSON); OSWorld tasks fall through to the global --max_steps.
    from gta1.sb_dataset import sb_max_steps

    max_steps = (
        args.max_steps
        if getattr(args, "sb_flat_max_steps", False)
        else sb_max_steps(example, args.max_steps)
    )
    if max_steps != args.max_steps:
        logger.info(
            "Using ScienceBoard per-task step budget %d (global --max_steps=%d)",
            max_steps,
            args.max_steps,
        )

    run_single_example(
        agent,
        env,
        example,
        max_steps,
        example["instruction"],
        args,
        example_result_dir,
        shared_scores,
        on_post_task_start=on_post_task_start,
        close_env=False,
        **rag,
    )


def _run_setup_only_task(
    env: DesktopEnv,
    example: dict,
    args: argparse.Namespace,
    example_result_dir: str,
    shared_scores: list,
    logger: logging.Logger,
) -> None:
    """Setup-only mode: run env.reset, capture post_setup.png, write status, skip agent.

    Used to validate that all tasks set up correctly across the benchmark.
    Output: post_setup.png + setup_capture.json under example_result_dir.
    """
    t_start = time.time()
    status: dict = {
        "task_id": os.path.basename(example_result_dir),
        "success": False,
        "started_at_unix": int(t_start),
    }
    try:
        obs = env.reset(task_config=example)
        setup_time_s = time.time() - t_start
        if not isinstance(obs, dict):
            obs = env._get_obs()
        screenshot_bytes = obs.get("screenshot") if isinstance(obs, dict) else None
        if not screenshot_bytes:
            raise RuntimeError("setup completed but screenshot observation is missing")
        screenshot_path = os.path.join(example_result_dir, "post_setup.png")
        with open(screenshot_path, "wb") as f:
            f.write(screenshot_bytes)
        setup_timing_s = getattr(env, "last_setup_timing_s", None)
        if isinstance(setup_timing_s, dict):
            clean_setup_timing = {}
            for key, value in setup_timing_s.items():
                try:
                    clean_setup_timing[key] = round(float(value), 3)
                except (TypeError, ValueError):
                    continue
            setup_timing_s = clean_setup_timing
            setup_timing_s["total_s"] = round(setup_time_s, 3)
        status["success"] = True
        status["screenshot_path"] = screenshot_path
        status["setup_time_s"] = round(setup_time_s, 3)
        if isinstance(setup_timing_s, dict):
            status["setup_timing_s"] = setup_timing_s
        shared_scores.append(1.0)

        # Write a minimal traj.jsonl so the monitor's existing setup-time
        # extraction (_compute_timing_stats reads first step's setup_time_s)
        # picks this up automatically on the task detail page and in aggregate
        # stats — no monitor changes needed for setup-only runs.
        action_ts = time.strftime("%Y%m%d@%H%M%S", time.localtime(t_start))
        traj_step = {
            "step_num": 1,
            "screenshot_file": "post_setup.png",
            "action_code": "SETUP_ONLY",
            "action_timestamp": action_ts,
            "setup_time_s": round(setup_time_s, 3),
        }
        if isinstance(setup_timing_s, dict):
            traj_step["setup_timing_s"] = setup_timing_s
        traj_path = os.path.join(example_result_dir, "traj.jsonl")
        recording_start_time = getattr(
            getattr(env, "setup_controller", None), "recording_start_time", None
        )
        with open(traj_path, "w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    _task_metadata_row(
                        args,
                        instruction=example.get("instruction"),
                        recording_start_time=recording_start_time,
                    ),
                    ensure_ascii=False,
                )
                + "\n"
            )
            f.write(json.dumps(traj_step, ensure_ascii=False) + "\n")
        write_monitor_status_snapshot(traj_path, traj_step)
    except Exception as e:
        status["error"] = str(e)
        logger.warning("setup_only failed: %s", e)
        shared_scores.append(0.0)
    finally:
        status["ended_at_unix"] = int(time.time())
        with open(
            os.path.join(example_result_dir, "setup_capture.json"),
            "w",
            encoding="utf-8",
        ) as f:
            json.dump(status, f, ensure_ascii=False, indent=2)
            f.write("\n")


def _process_single_task(
    task_item: Tuple[str, str],
    args: argparse.Namespace,
    env: DesktopEnv,
    agent,  # Can be GTA1Agent, OpenCUAAgent, UITarsAgent, or None
    shared_scores: list,
    logger: logging.Logger,
    example_result_dir: str | None = None,
    run_instance_ids=None,
    on_post_task_start=None,  # Callback when post-task evaluation begins
):
    """Process a single task from the queue.

    Returns True on completion and False when a non-retryable task error was
    recorded. Raises InstanceFailedError on VM-level failure.
    """
    domain, example_id = task_item
    example = None
    try:
        example = _load_task_example(args, task_item)
        logger.info(f"[{current_process().name}][Domain]: {domain}")
        logger.info(f"[{current_process().name}][Example ID]: {example_id}")
        logger.info(
            f"[{current_process().name}][Instruction]: {example['instruction']}"
        )
        if not example_result_dir:
            example_result_dir = _get_example_result_dir(args, domain, example_id)
        _ensure_result_dir(example_result_dir)
        try:
            _save_vnc_url(env, example_result_dir)
        except Exception:
            pass
        try:
            if getattr(args, "setup_only", False):
                _run_setup_only_task(
                    env, example, args, example_result_dir, shared_scores, logger
                )
            else:
                _run_gta1_task(
                    agent,
                    env,
                    example,
                    args,
                    task_item,
                    example_result_dir,
                    shared_scores,
                    logger,
                    on_post_task_start=on_post_task_start,
                )
            return True

        except Exception as e:
            try:
                write_qemu_crash_bundle(
                    example_result_dir,
                    e,
                    env=env,
                    agent=agent,
                    args=args,
                    logger=logger,
                )
            except Exception as bundle_error:
                logger.debug(
                    "Could not capture task-level QEMU crash bundle: %s", bundle_error
                )
            _invalidate_agent_warm_pool(agent, "task exception")
            instruction = (
                example.get("instruction") if isinstance(example, dict) else None
            )
            _handle_task_error(
                e,
                env,
                args,
                domain,
                example_id,
                example_result_dir,
                logger,
                instruction=instruction,
                agent=agent,
            )
            return False  # Only reached for non-retryable errors (Google 2FA)
    except Exception as e:
        try:
            write_qemu_crash_bundle(
                example_result_dir or _get_example_result_dir(args, domain, example_id),
                e,
                env=env,
                agent=agent,
                args=args,
                logger=logger,
            )
        except Exception as bundle_error:
            logger.debug(
                "Could not capture task-level QEMU crash bundle: %s", bundle_error
            )
        _invalidate_agent_warm_pool(agent, "task-level exception")
        error_msg = f"Task-level error in {current_process().name}: {e}"
        logger.error(error_msg)
        import traceback

        logger.error(traceback.format_exc())
        if example_result_dir:
            try:
                write_task_failure(
                    example_result_dir,
                    build_task_failure_payload(
                        domain=domain,
                        example_id=example_id,
                        message=str(e),
                        error_type=e.__class__.__name__,
                        phase="task_level",
                        provider=getattr(args, "provider_name", "") or "",
                    ),
                )
            except Exception:
                pass
        raise  # Re-raise so worker can catch InstanceFailedError for VM-replace retry
