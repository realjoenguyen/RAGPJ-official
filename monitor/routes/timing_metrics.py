"""Pure metric helpers for monitor timing routes."""

from __future__ import annotations

from typing import Any

from routes.timing_value_utils import optional_float as _optional_float
from routes.timing_value_utils import positive_float as _positive_float
from routes.timing_value_utils import positive_int as _positive_int


_ROLLOUT_CANDIDATE_DETAIL_KEYS = (
    "active_window_s",
    "loading_tracker_s",
    "state_assert_s",
    "post_loadvm_s",
    "vlc_rect_s",
)

_ROLLOUT_PARALLEL_SPLIT_BARRIER_KEYS = (
    "parallel_worker_barrier_s",
    "parallel_rollout_barrier_s",
)

_ROLLOUT_PARALLEL_OVERHEAD_DETAIL_KEYS = (
    "parallel_qemu_cmd_s",
    "parallel_pause_main_s",
    "parallel_resume_main_s",
    "parallel_overlay_s",
    "parallel_prewarm_s",
    "parallel_vmstate_copy_s",
    "parallel_port_alloc_s",
    "parallel_vm_launch_s",
    "parallel_vm_stop_s",
    "parallel_cleanup_s",
    "parallel_finalize_s",
)

_ROLLOUT_PARALLEL_OVERHEAD_PHASE_KEYS = (
    "savevm_s",
    "pre_grounding_s",
    "ref_screenshot_s",
    "policy_s",
    "grounding_s",
    "eval_s",
    "action_exec_s",
    "ui_settle_s",
    "screenshot_s",
    *_ROLLOUT_CANDIDATE_DETAIL_KEYS,
    "loadvm_s",
    "recovery_s",
)


def _parallel_barrier_detail_seconds(rollout_sub_timings: dict[str, Any]) -> float:
    split_s = sum(
        _positive_float(rollout_sub_timings.get(key))
        for key in _ROLLOUT_PARALLEL_SPLIT_BARRIER_KEYS
    )
    if split_s > 0.0:
        return split_s
    return _positive_float(rollout_sub_timings.get("parallel_barrier_s"))


def rollout_parallel_overhead_seconds(rollout_sub_timings: dict[str, Any]) -> float:
    """Return explicit or derived parallel rollout overhead seconds.

    New runs store ``parallel_overhead_s`` directly. Older runs only stored
    ``total_s`` plus narrower subphase timers, so derive the residual for
    monitor display.
    """
    explicit = _optional_float(rollout_sub_timings.get("parallel_overhead_s"))
    if explicit is not None:
        return max(0.0, explicit)

    total_s = _optional_float(rollout_sub_timings.get("total_s"))
    if total_s is None or total_s <= 0.0:
        return 0.0

    detail_s = _parallel_barrier_detail_seconds(rollout_sub_timings) + sum(
        _positive_float(rollout_sub_timings.get(key))
        for key in _ROLLOUT_PARALLEL_OVERHEAD_DETAIL_KEYS
    )
    state0_blocking_s = _positive_float(
        rollout_sub_timings.get(
            "state0_wait_s",
            rollout_sub_timings.get("state0_capture_s"),
        )
    )
    visible_s = (
        sum(
            _positive_float(rollout_sub_timings.get(key))
            for key in _ROLLOUT_PARALLEL_OVERHEAD_PHASE_KEYS
        )
        + state0_blocking_s
        + detail_s
    )
    return detail_s + max(0.0, total_s - visible_s)


_ROLE_VLLM_WAIT_KEYS = {
    "policy": (
        "policy_vllm_unavailable_wait_s",
        "planner_vllm_unavailable_wait_s",
    ),
    "judge": ("judge_vllm_unavailable_wait_s",),
    "grounding": ("grounding_vllm_unavailable_wait_s",),
}


def step_vllm_unavailable_wait_seconds(
    step: dict[str, Any],
    role: str | None = None,
) -> float:
    """Return vLLM-unavailable wait seconds recorded on a trajectory step."""
    if role is not None:
        for key in _ROLE_VLLM_WAIT_KEYS.get(role, ()):
            if key in step and step.get(key) is not None:
                return _positive_float(step.get(key))
        return 0.0

    if (
        "vllm_unavailable_wait_s" in step
        and step.get("vllm_unavailable_wait_s") is not None
    ):
        return _positive_float(step.get("vllm_unavailable_wait_s"))

    return sum(
        step_vllm_unavailable_wait_seconds(step, role=role_name)
        for role_name in _ROLE_VLLM_WAIT_KEYS
    )


def _effective_seconds(raw_seconds: Any, wait_seconds: float) -> float:
    raw = _positive_float(raw_seconds)
    wait = _positive_float(wait_seconds)
    return max(0.0, raw - wait)


def step_effective_llm_seconds(step: dict[str, Any]) -> float | None:
    """Return step LLM seconds excluding recorded vLLM-unavailable waits."""
    if "llm_runtime_s" not in step or step.get("llm_runtime_s") is None:
        return None
    return _effective_seconds(
        step.get("llm_runtime_s"),
        step_vllm_unavailable_wait_seconds(step),
    )


def step_effective_role_seconds(
    step: dict[str, Any],
    seconds_key: str,
    *,
    role: str,
) -> float | None:
    """Return a phase timing field excluding recorded vLLM-unavailable wait."""
    if seconds_key not in step or step.get(seconds_key) is None:
        return None
    return _effective_seconds(
        step.get(seconds_key),
        step_vllm_unavailable_wait_seconds(step, role=role),
    )


def step_judge_call_seconds(
    step: dict[str, Any],
    *,
    rwom_run: bool = False,
) -> float | None:
    """Return the judge-stage seconds represented by one trajectory step."""
    if rwom_run:
        rwom_judge_s = _optional_float(step.get("rwom_judge_call_s"))
        if rwom_judge_s is not None:
            return rwom_judge_s

        policy_to_judge_s = _optional_float(step.get("policy_to_judge_s"))
        if policy_to_judge_s is None:
            policy_to_judge_s = _optional_float(step.get("planner_to_judge_s"))
        rollout_s = _optional_float(step.get("rollout_call_s"))
        if policy_to_judge_s is not None and rollout_s is not None:
            return max(0.0, policy_to_judge_s - rollout_s)

    if "judge_call_s" not in step or step.get("judge_call_s") is None:
        return None
    return _optional_float(step.get("judge_call_s"))


def step_is_gt_rollout_judge_step(
    step: dict[str, Any],
    *,
    gt_rollout_run: bool = False,
) -> bool:
    """Return true when ``judge_call_s`` is the GT-rollout judge call itself."""
    if _optional_float(step.get("rwom_judge_call_s")) is not None:
        return False
    if gt_rollout_run and _optional_float(step.get("judge_call_s")) is not None:
        return True
    if _optional_float(step.get("rollout_call_s")) is None:
        return False
    return step.get("gt_rollouts") is not None or isinstance(
        step.get("rollout_sub_timings"), dict
    )


def step_summary_judge_seconds(
    step: dict[str, Any],
    *,
    rwom_run: bool = False,
    gt_rollout_run: bool = False,
) -> float | None:
    """Return the judge seconds used by aggregate/summary timing views."""
    judge_call_s = step_judge_call_seconds(step, rwom_run=rwom_run)
    if judge_call_s is None:
        return None
    if step_is_gt_rollout_judge_step(step, gt_rollout_run=gt_rollout_run):
        return _positive_float(judge_call_s)
    return max(
        0.0,
        judge_call_s - step_vllm_unavailable_wait_seconds(step, role="judge"),
    )


def _active_candidate_indexes(rollout_sub_timings: dict[str, Any]) -> set[int] | None:
    per_candidate = rollout_sub_timings.get("per_candidate_settle_s")
    if not isinstance(per_candidate, list):
        return None

    active = {
        idx
        for idx, settle_s in enumerate(per_candidate)
        if _positive_float(settle_s) > 0.0
    }
    return active or None


def _candidate_step_count(candidate_rollout: Any) -> int:
    if candidate_rollout is None:
        return 0
    if isinstance(candidate_rollout, list):
        return len(candidate_rollout)
    return 1


def _step_count_from_candidate_sequence(
    sequence: Any,
    active_indexes: set[int] | None,
) -> int:
    if not isinstance(sequence, list):
        return 0

    total = 0
    for idx, candidate_rollout in enumerate(sequence):
        if active_indexes is not None and idx not in active_indexes:
            continue
        total += _candidate_step_count(candidate_rollout)
    return total


def _rollout_horizon_from_args(model_args: dict[str, Any] | None) -> int:
    if not isinstance(model_args, dict):
        return 1
    if not model_args.get("gt_rollout"):
        return 1
    return _positive_int(model_args.get("rollout_horizon")) or 1


def rollout_settle_event_count(
    step: dict[str, Any],
    rollout_sub_timings: dict[str, Any],
    *,
    model_args: dict[str, Any] | None = None,
) -> int:
    """Return the number of rollout UI-settle events represented by a step.

    For multi-horizon GT rollout, each candidate contributes one settle event
    per executed horizon step. Older runs may not store this count directly, so
    derive it from persisted rollout action/screenshot lists before falling
    back to K times the configured horizon.
    """
    recorded = _positive_int(rollout_sub_timings.get("rollout_step_count"))
    if recorded:
        return recorded

    active_indexes = _active_candidate_indexes(rollout_sub_timings)
    for key in ("gt_rollouts_actions", "gt_rollouts", "gt_rollouts_grounded"):
        count = _step_count_from_candidate_sequence(step.get(key), active_indexes)
        if count > 0:
            return count

    n_candidates = _positive_int(rollout_sub_timings.get("n_candidates"))
    if n_candidates <= 0:
        return 0
    return n_candidates * _rollout_horizon_from_args(model_args)


def step_combined_settle_totals(
    step: dict[str, Any],
    *,
    model_args: dict[str, Any] | None = None,
) -> tuple[float, int]:
    """Return ``(settle_seconds, settle_event_count)`` for one traj step."""
    settle_total_s = 0.0
    settle_events = 0

    info = step.get("info")
    if isinstance(info, dict):
        main_settle_s = _positive_float(info.get("main_vm_settle_s"))
        if main_settle_s > 0.0:
            settle_total_s += main_settle_s
            settle_events += 1

    rollout_sub_timings = step.get("rollout_sub_timings")
    if isinstance(rollout_sub_timings, dict):
        rollout_settle_s = _positive_float(rollout_sub_timings.get("ui_settle_s"))
        rollout_events = rollout_settle_event_count(
            step,
            rollout_sub_timings,
            model_args=model_args,
        )
        if rollout_settle_s > 0.0 and rollout_events > 0:
            settle_total_s += rollout_settle_s
            settle_events += rollout_events

    return settle_total_s, settle_events
