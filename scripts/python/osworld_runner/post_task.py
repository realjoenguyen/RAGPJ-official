from __future__ import annotations

import json
import logging
import os
import time

from lib_results_logger import log_task_completion

from .common import (
    POST_TASK_FAIL_SETTLE_SECONDS,
    POST_TASK_SETTLE_PRE_SLEEP_SECONDS,
    POST_TASK_SETTLE_SECONDS,
    logger,
)
from .diagnostics import _sample_host_pressure, _wait_for_vm_before_evaluation
from .recording import (
    _best_effort_save_recording,
    _save_call_human_recording,
    _save_recording_with_fallback,
    _stop_recording_without_save,
)
from .trajectory import (
    _next_traj_step_num,
    write_evaluation_details,
    write_monitor_status_snapshot,
)


def _evaluate_task_result(env, example, example_result_dir, scores, args):
    try:
        result = env.evaluate()
    except Exception as exc:
        if not getattr(exc, "marks_task_error", False):
            raise
        # The evaluator could not score the task (e.g. its guest request
        # failed): ERROR, not 0, so a plain --resume reruns it.
        logger.error("Evaluation unavailable; marking task ERROR: %s", exc)
        with open(
            os.path.join(example_result_dir, "result.txt"), "w", encoding="utf-8"
        ) as f:
            f.write("ERROR\n")
        traj_path = os.path.join(example_result_dir, "traj.jsonl")
        write_monitor_status_snapshot(
            traj_path,
            {
                "step_num": max(0, _next_traj_step_num(traj_path) - 1),
                "done": True,
                "Error": str(exc),
            },
        )
        import lib_results_logger

        lib_results_logger.log_task_error(example, str(exc), example_result_dir, args)
        return "ERROR"
    logger.info("Result: %.2f", result)
    scores.append(result)
    with open(
        os.path.join(example_result_dir, "result.txt"), "w", encoding="utf-8"
    ) as f:
        f.write(f"{result}\n")
    evaluation_details = getattr(env, "_last_evaluation_details", None)
    write_evaluation_details(example_result_dir, result, details=evaluation_details)
    traj_path = os.path.join(example_result_dir, "traj.jsonl")
    write_monitor_status_snapshot(
        traj_path,
        {
            "step_num": max(0, _next_traj_step_num(traj_path) - 1),
            "done": True,
            "Error": None,
        },
    )
    log_task_completion(example, result, example_result_dir, args)
    return result


def _result_succeeded(result) -> bool:
    try:
        return float(result) > 0.0
    except (TypeError, ValueError):
        return False


def _save_recording_after_result(env, example_result_dir, result, save_recording):
    save_success = os.getenv("SAVE_SUCCESS_RECORDINGS", "").strip().lower()
    if _result_succeeded(result) and save_success not in {"1", "true", "yes", "on"}:
        _stop_recording_without_save(
            env,
            example_result_dir,
            "Recording skipped because task succeeded.",
        )
        return
    save_recording()


def _last_action_is_fail(env) -> bool:
    action_history = getattr(env, "action_history", None)
    if not action_history:
        return False
    last_action = action_history[-1]
    return last_action == "FAIL" or (
        isinstance(last_action, dict) and last_action.get("action_type") == "FAIL"
    )


def _can_evaluate_without_live_vm(env, example) -> bool:
    evaluator = getattr(env, "evaluator", None)
    if not isinstance(evaluator, dict):
        evaluator = example.get("evaluator", {}) if isinstance(example, dict) else {}
    if not isinstance(evaluator, dict):
        return False
    return evaluator.get("func") == "infeasible" and not evaluator.get("postconfig")


def _cleanup_runtime_logger(runtime_logger):
    for handler in list(runtime_logger.handlers):
        try:
            runtime_logger.removeHandler(handler)
            handler.close()
        except Exception:
            pass


def _close_env_if_needed(env, close_env):
    if not close_env:
        return False
    try:
        env.close()
        return True
    except Exception as e:
        logger.warning("Error closing env: %s", e)
        return False


def _log_post_task_timing(
    t0, t_after_sleep, t_after_eval, t_after_recording, example_result_dir=None
):
    t_end = time.perf_counter()
    total_s = t_end - t0
    logger.info(
        "Post-task timing: sleep=%.1fs evaluate=%.1fs recording=%.1fs close=%.1fs total=%.1fs",
        t_after_sleep - t0,
        t_after_eval - t_after_sleep,
        t_after_recording - t_after_eval,
        t_end - t_after_recording,
        total_s,
    )
    if example_result_dir:
        try:
            traj_path = os.path.join(example_result_dir, "traj.jsonl")
            with open(traj_path, "a", encoding="utf-8") as tf:
                tf.write(json.dumps({"post_task_time_s": round(total_s, 3)}) + "\n")
        except Exception as e:
            logger.debug("Failed to record post_task_time_s in traj.jsonl: %s", e)


def _notify_post_task_done(on_post_task_done):
    if on_post_task_done:
        try:
            on_post_task_done()
        except Exception as e:
            logger.warning("Post-task callback failed: %s", e)


def _noop():
    pass


def _append_post_task_error(example_result_dir, example, err):
    """Record post-task evaluation failure as an explicit task error in traj.jsonl."""
    try:
        traj_path = os.path.join(example_result_dir, "traj.jsonl")
        step_num = _next_traj_step_num(traj_path)
        traj_entry = {
            "Error": f"{example.get('id', 'unknown_task')} - post-task failure: {type(err).__name__}: {err}",
            "step_num": step_num,
        }
        with open(traj_path, "a", encoding="utf-8") as tf:
            tf.write(json.dumps(traj_entry) + "\n")
        write_monitor_status_snapshot(traj_path, traj_entry)
    except Exception:
        pass


def _settle_before_post_task_evaluation(env, args):
    """Wait for final UI stability before evaluation.

    `POST_TASK_SETTLE_SECONDS` remains the hard cap / fixed-sleep fallback.
    When `--adaptive_settle_post_task` is enabled, wait a fixed pre-sleep first
    so artifacts have time to flush, then adaptive-settle with the remaining
    budget.
    """
    settle_sleep = POST_TASK_SETTLE_SECONDS
    if settle_sleep <= 0:
        logger.info(
            "Post-task: settle disabled (POST_TASK_SETTLE_SECONDS=%.1f)",
            settle_sleep,
        )
        return

    slept_s = 0.0
    if getattr(args, "adaptive_settle_post_task", True):
        try:
            from desktop_env.controllers.browser_loading import (
                BROWSER_EXTENDED_SETTLE_MAX_S,
            )
            from desktop_env.controllers.settle import adaptive_settle

            loading_check = None
            extended_max_s = None
            build_loading_check = getattr(env, "_build_browser_loading_check", None)
            if callable(build_loading_check):
                loading_check = build_loading_check()
                if loading_check is not None:
                    extended_max_s = BROWSER_EXTENDED_SETTLE_MAX_S

            pre_sleep_s = max(
                0.0,
                min(float(POST_TASK_SETTLE_PRE_SLEEP_SECONDS), settle_sleep),
            )
            adaptive_budget_s = max(0.0, settle_sleep - pre_sleep_s)
            if pre_sleep_s > 0:
                logger.info(
                    "Post-task: pre-sleeping %.1fs before adaptive settle "
                    "(remaining cap=%.1fs)",
                    pre_sleep_s,
                    adaptive_budget_s,
                )
                time.sleep(pre_sleep_s)
                slept_s = pre_sleep_s
            if adaptive_budget_s <= 0:
                logger.info(
                    "Post-task adaptive settle complete: elapsed=%.1fs checks=0",
                    slept_s,
                )
                return

            logger.info(
                "Post-task: adaptive settling before evaluation (cap=%.1fs)",
                adaptive_budget_s,
            )
            elapsed_s, checks = adaptive_settle(
                getattr(env, "controller", None),
                max_s=adaptive_budget_s,
                loading_check=loading_check,
                extended_max_s=extended_max_s,
            )
            logger.info(
                "Post-task adaptive settle complete: elapsed=%.1fs checks=%d",
                slept_s + elapsed_s,
                checks,
            )
            return
        except Exception as e:
            remaining_sleep = max(0.0, settle_sleep - slept_s)
            logger.warning(
                "Post-task adaptive settle failed; falling back to fixed %.1fs sleep "
                "after %.1fs pre-sleep: %s",
                remaining_sleep,
                slept_s,
                e,
            )
            if remaining_sleep <= 0:
                return
            settle_sleep = remaining_sleep

    logger.info("Post-task: settling for %.1fs", settle_sleep)
    time.sleep(settle_sleep)


def _do_post_task(
    env,
    example,
    example_result_dir,
    scores,
    args,
    close_env,
    call_human_unresolved,
    runtime_logger,
    defer_post_task,
    on_post_task_done,
):
    """Evaluate task result, save recording, optionally close env."""
    t0 = time.perf_counter()
    t_after_sleep = t0
    t_after_eval = t0
    t_after_recording = t0
    env_closed = False
    _cleanup_evaluator_handlers = _noop
    try:
        if call_human_unresolved:
            logger.info("Post-task: skipping evaluation — CALL_HUMAN unresolved")
            _save_call_human_recording(env, example_result_dir)
            return

        terminal_fail = _last_action_is_fail(env)
        if terminal_fail or _can_evaluate_without_live_vm(env, example):
            if terminal_fail:
                logger.info(
                    "Post-task: terminal FAIL bypassing full settle and VM probe"
                )
            else:
                logger.info(
                    "Post-task: evaluator does not require live VM; "
                    "evaluating before VM probe"
                )
            if terminal_fail and POST_TASK_FAIL_SETTLE_SECONDS > 0:
                logger.info(
                    "Post-task: terminal FAIL pre-evaluation guard %.1fs",
                    POST_TASK_FAIL_SETTLE_SECONDS,
                )
                time.sleep(POST_TASK_FAIL_SETTLE_SECONDS)
            t_after_sleep = time.perf_counter()
            _cleanup_evaluator_handlers = _add_evaluator_handlers(example_result_dir)
            result = _evaluate_task_result(
                env, example, example_result_dir, scores, args
            )
            t_after_eval = time.perf_counter()
            _save_recording_after_result(
                env,
                example_result_dir,
                result,
                lambda: _best_effort_save_recording(env, example_result_dir),
            )
            t_after_recording = time.perf_counter()
            env_closed = _close_env_if_needed(env, close_env)
            return

        _settle_before_post_task_evaluation(env, args)
        t_after_sleep = time.perf_counter()

        pre_eval_base = _wait_for_vm_before_evaluation(env, example)
        _cleanup_evaluator_handlers = _add_evaluator_handlers(example_result_dir)
        result = _evaluate_task_result(env, example, example_result_dir, scores, args)
        t_after_eval = time.perf_counter()
        _save_recording_after_result(
            env,
            example_result_dir,
            result,
            lambda: _save_recording_with_fallback(
                env, example_result_dir, pre_eval_base
            ),
        )

        t_after_recording = time.perf_counter()
        env_closed = _close_env_if_needed(env, close_env)

    except Exception as e:
        logger.exception(
            "Post-task failed for %s: %s", example.get("id", "unknown_task"), e
        )
        _best_effort_save_recording(env, example_result_dir)
        if defer_post_task:
            _append_post_task_error(example_result_dir, example, e)
        else:
            raise

    finally:
        try:
            _cleanup_evaluator_handlers()
        except Exception:
            pass
        _cleanup_runtime_logger(runtime_logger)
        if close_env and not env_closed:
            _close_env_if_needed(env, close_env)
        _log_post_task_timing(
            t0,
            t_after_sleep,
            t_after_eval,
            t_after_recording,
            example_result_dir=example_result_dir,
        )
        _notify_post_task_done(on_post_task_done)


def setup_logger(example, example_result_dir):
    runtime_logger = logging.getLogger(f"desktopenv.example.{example['id']}")
    runtime_logger.setLevel(logging.DEBUG)
    runtime_logger.addHandler(
        logging.FileHandler(os.path.join(example_result_dir, "runtime.log"))
    )
    return runtime_logger


def _add_evaluator_handlers(example_result_dir: str):
    """Add a FileHandler to evaluator loggers so their output goes to this task's runtime.log.
    Returns a cleanup function that removes the handlers (call after post-task work)."""
    log_path = os.path.join(example_result_dir, "runtime.log")
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setLevel(logging.DEBUG)
    added = []
    for name in (
        "desktopenv.setup",
        "desktopenv.getters.chrome",
        "desktopenv.metrics.chrome",
        "desktopenv.metrics.utils",
    ):
        log = logging.getLogger(name)
        log.setLevel(logging.DEBUG)
        log.addHandler(handler)
        added.append((log, handler))

    def _cleanup():
        for log, h in added:
            log.removeHandler(h)
        handler.close()

    return _cleanup
