"""Payload assembly for /api/running-time-aggregate."""

from __future__ import annotations


def snapshot_gate_limit_info() -> dict:
    """Return snapshot gate limit metadata for monitor display."""
    from desktop_env.snapshot_gate import snapshot_gate_limit, snapshot_gate_limit_label

    limit, env_var = snapshot_gate_limit()
    return {
        "max_concurrent": limit,
        "env_var": env_var,
        "label": snapshot_gate_limit_label(),
    }


def _rollout_sub_breakdown(
    keys,
    sums,
    count,
    *,
    display_keys=(),
    display_sums=None,
    display_count=0,
    display_source_count=None,
    use_display_breakdown=True,
):
    if count <= 0:
        return None
    breakdown = {k: round(float(sums.get(k, 0.0)) / count, 1) for k in keys}
    if use_display_breakdown and display_count > 0 and display_sums is not None:
        for key in display_keys:
            if key in breakdown:
                breakdown[key] = round(
                    float(display_sums.get(key, 0.0)) / display_count,
                    1,
                )
        source_count = (
            display_count if display_source_count is None else display_source_count
        )
        if source_count > 0:
            breakdown["breakdown_source"] = "slowest_candidate"
    return breakdown


def _wall_percentiles(values):
    if not values:
        return None, None
    sorted_wall = sorted(values)
    n = len(sorted_wall)
    return sorted_wall[int(n * 0.5)], sorted_wall[min(int(n * 0.9), n - 1)]


def _mean_residual_wall_seconds(elapsed, completed_walls):
    """Expected remaining step wall of a task already `elapsed` seconds in.

    Mean of (wall - elapsed) over completed tasks that ran longer; 0 when the
    task already outlasted every completed one (assume it is about to finish).
    """
    longer = [w - elapsed for w in completed_walls if w > elapsed]
    return sum(longer) / len(longer) if longer else 0.0


def _censored_mean_wall_seconds(completed_walls, active_walls):
    """Kaplan-Meier mean task wall, counting running tasks as censored.

    The plain completed mean is biased short mid-run (short tasks finish
    first); a running task's elapsed wall is a lower bound on its full wall.
    """
    # At equal walls, completions go before censored (running) tasks.
    events = sorted(
        [(w, True) for w in completed_walls] + [(w, False) for w in active_walls],
        key=lambda event: (event[0], not event[1]),
    )
    at_risk = len(events)
    survival, mean, prev = 1.0, 0.0, 0.0
    for wall, finished in events:
        mean += survival * (wall - prev)
        prev = wall
        if finished:
            survival *= (at_risk - 1) / at_risk
        at_risk -= 1
    return mean


def build_aggregate_payload(context: dict):
    """Build the aggregate route payload from collected timing stats."""
    _ROLLOUT_SUB_KEYS = context["_ROLLOUT_SUB_KEYS"]
    _ROLLOUT_DISPLAY_KEYS = context.get("_ROLLOUT_DISPLAY_KEYS", ())
    _count_active_vms_by_host = context["_count_active_vms_by_host"]
    _get_extra_host_infos = context["_get_extra_host_infos"]
    _get_monitor_host_info = context["_get_monitor_host_info"]
    _read_autoscaler_state = context["_read_autoscaler_state"]
    active_grounding_values = context["active_grounding_values"]
    active_judge_values = context["active_judge_values"]
    active_llm_values = context.get("active_llm_values", [])
    active_policy_values = context["active_policy_values"]
    active_set = context["active_set"]
    all_task_wall_seconds = context["all_task_wall_seconds"]
    combined_settle_count = context["combined_settle_count"]
    combined_settle_sum = context["combined_settle_sum"]
    completed_task_wall_seconds = context.get("completed_task_wall_seconds", [])
    active_task_wall_seconds = context.get("active_task_wall_seconds", [])
    deferred_set = context["deferred_set"]
    earliest_time = context["earliest_time"]
    format_duration = context["format_duration"]
    get_run_runtime_from_logs = context["get_run_runtime_from_logs"]
    get_run_start_timestamp = context["get_run_start_timestamp"]
    get_worker_phase_counts = context["get_worker_phase_counts"]
    get_worker_provider_counts = context["get_worker_provider_counts"]
    grounding_time_per_step_values = context["grounding_time_per_step_values"]
    gt_rollout_mismatch_state_count = int(
        context.get("gt_rollout_mismatch_state_count") or 0
    )
    gt_rollout_run = context["gt_rollout_run"]
    gt_rollout_total_state_count = int(context.get("gt_rollout_total_state_count") or 0)
    guest_mem_used_values = context["guest_mem_used_values"]
    judge_time_per_step_values = context["judge_time_per_step_values"]
    latest_session_start_epoch = context["latest_session_start_epoch"]
    latest_time = context["latest_time"]
    llm_seen = context["llm_seen"]
    llm_time_per_step_values = context["llm_time_per_step_values"]
    model_args = context["model_args"]
    parallel_rollout_run = bool(
        isinstance(model_args, dict)
        and (
            model_args.get("parallel_rollout")
            or model_args.get("parallel_rollout_max_ram")
        )
    )
    no_googledrive = context["no_googledrive"]
    num_tasks_with_post_task_time = context["num_tasks_with_post_task_time"]
    num_tasks_with_proposed_actions = context["num_tasks_with_proposed_actions"]
    num_tasks_with_setup_time = context["num_tasks_with_setup_time"]
    num_tasks_with_steps = context["num_tasks_with_steps"]
    num_completed_tasks_with_steps = context.get("num_completed_tasks_with_steps", 0)
    os = context["os"]
    planner_time_per_step_values = context["planner_time_per_step_values"]
    planner_to_judge_per_step_values = context["planner_to_judge_per_step_values"]
    policy_call_sum = float(context.get("policy_call_sum", 0.0) or 0.0)
    policy_call_count = int(context.get("policy_call_count", 0) or 0)
    active_policy_call_sum = float(context.get("active_policy_call_sum", 0.0) or 0.0)
    active_policy_call_count = int(context.get("active_policy_call_count", 0) or 0)
    policy_time_per_step_values = context["policy_time_per_step_values"]
    post_task_timing_counts = context["post_task_timing_counts"]
    post_task_timing_sums = context["post_task_timing_sums"]
    ranker_time_per_step_values = context["ranker_time_per_step_values"]
    read_current_aws_instances = context["read_current_aws_instances"]
    results_path = context["results_path"]
    retry_requests_per_task_values = context["retry_requests_per_task_values"]
    retry_time_by_phase_sums = context.get("retry_time_by_phase_sums", {})
    retry_time_step_count = context.get("retry_time_step_count", 0)
    rollout_sub_count = context["rollout_sub_count"]
    rollout_sub_sums = context["rollout_sub_sums"]
    rollout_display_sub_count = context.get("rollout_display_sub_count", 0)
    rollout_display_sub_sums = context.get("rollout_display_sub_sums", {})
    rollout_display_slowest_count = context.get("rollout_display_slowest_count", 0)
    rollout_time_per_step_values = context["rollout_time_per_step_values"]
    run_id = context["run_id"]
    since_ts = context["since_ts"]
    setup_timing_counts = context.get("setup_timing_counts", {})
    setup_timing_sums = context.get("setup_timing_sums", {})
    snapshot_gate_slot_wait_event_count = context["snapshot_gate_slot_wait_event_count"]
    snapshot_gate_wait_count = context["snapshot_gate_wait_count"]
    snapshot_gate_wait_sum = context["snapshot_gate_wait_sum"]
    summarize_run_task_completion = context["summarize_run_task_completion"]
    task_count_with_wall = context["task_count_with_wall"]
    time = context["time"]
    tokens_seen = context["tokens_seen"]
    total_llm_seconds = context["total_llm_seconds"]
    total_llm_tokens = context["total_llm_tokens"]
    total_post_task_time = context["total_post_task_time"]
    total_proposed_actions = context["total_proposed_actions"]
    total_setup_time = context["total_setup_time"]
    total_steps_all_tasks = context["total_steps_all_tasks"]
    total_steps_completed_tasks = context.get("total_steps_completed_tasks", 0)
    total_wall_seconds = context["total_wall_seconds"]
    vm_results_path = context["vm_results_path"]
    worker_active_set = context["worker_active_set"]

    running_seconds = None
    session_runtime = get_run_runtime_from_logs(run_id)
    if session_runtime is not None:
        running_seconds = int(session_runtime["running_seconds"])
    else:
        run_start = get_run_start_timestamp(results_path)
        start_time = run_start if run_start is not None else earliest_time
        if start_time is not None and latest_time is not None:
            now = time.time()
            end_time = (
                latest_time if (now - latest_time) > 300 else max(latest_time, now)
            )
            running_seconds = int(max(0, round(end_time - start_time)))

    avg_proposed_actions = (
        total_proposed_actions / num_tasks_with_proposed_actions
        if num_tasks_with_proposed_actions > 0
        else None
    )
    avg_setup_time_seconds = (
        total_setup_time / num_tasks_with_setup_time
        if num_tasks_with_setup_time > 0
        else None
    )
    avg_post_task_time_seconds = (
        total_post_task_time / num_tasks_with_post_task_time
        if num_tasks_with_post_task_time > 0
        else None
    )
    avg_snapshot_gate_wait_seconds = (
        snapshot_gate_wait_sum / snapshot_gate_wait_count
        if snapshot_gate_wait_count > 0
        else None
    )
    avg_post_task_timing_seconds = {
        key: (
            post_task_timing_sums[key] / post_task_timing_counts[key]
            if post_task_timing_counts[key] > 0
            else None
        )
        for key in post_task_timing_sums
    }
    avg_setup_timing_seconds = {
        key: (
            setup_timing_sums.get(key, 0.0) / setup_timing_counts[key]
            if setup_timing_counts.get(key, 0) > 0
            else None
        )
        for key in ("vm_reset_start", "task_setup", "agent_prep")
    }
    avg_llm_time_per_step_seconds = (
        sum(llm_time_per_step_values) / len(llm_time_per_step_values)
        if llm_time_per_step_values
        else None
    )
    avg_planner_time_per_step_seconds = (
        sum(planner_time_per_step_values) / len(planner_time_per_step_values)
        if planner_time_per_step_values
        else None
    )
    avg_policy_time_per_step_seconds = None
    if policy_call_count > 0:
        avg_policy_time_per_step_seconds = policy_call_sum / float(policy_call_count)
    elif policy_time_per_step_values:
        avg_policy_time_per_step_seconds = sum(policy_time_per_step_values) / len(
            policy_time_per_step_values
        )
    avg_judge_time_per_step_seconds = (
        sum(judge_time_per_step_values) / len(judge_time_per_step_values)
        if judge_time_per_step_values
        else None
    )
    avg_planner_to_judge_per_step_seconds = (
        sum(planner_to_judge_per_step_values) / len(planner_to_judge_per_step_values)
        if planner_to_judge_per_step_values
        else None
    )
    avg_grounding_time_per_step_seconds = (
        sum(grounding_time_per_step_values) / len(grounding_time_per_step_values)
        if grounding_time_per_step_values
        else None
    )
    avg_rollout_time_per_step_seconds = (
        sum(rollout_time_per_step_values) / len(rollout_time_per_step_values)
        if rollout_time_per_step_values
        else None
    )
    avg_ranker_time_per_step_seconds = (
        sum(ranker_time_per_step_values) / len(ranker_time_per_step_values)
        if ranker_time_per_step_values
        else None
    )
    avg_retry_requests_per_task = (
        sum(retry_requests_per_task_values) / len(retry_requests_per_task_values)
        if retry_requests_per_task_values
        else None
    )
    avg_retry_time_per_step_by_phase_seconds = None
    avg_retry_time_per_step_by_phase = None
    if retry_time_step_count > 0:
        avg_retry_time_per_step_by_phase_seconds = {
            phase: float(retry_time_by_phase_sums.get(phase, 0.0) or 0.0)
            / float(retry_time_step_count)
            for phase in ("policy", "grounding", "judge")
        }
        avg_retry_time_per_step_by_phase = {
            phase: format_duration(value)
            for phase, value in avg_retry_time_per_step_by_phase_seconds.items()
        }
    avg_guest_mem_used_mb = (
        round(sum(guest_mem_used_values) / len(guest_mem_used_values))
        if guest_mem_used_values
        else None
    )
    max_guest_mem_used_mb = (
        round(max(guest_mem_used_values)) if guest_mem_used_values else None
    )
    # Active-task-only averages (currently running VMs)
    active_avg_llm = (
        sum(active_llm_values) / len(active_llm_values) if active_llm_values else None
    )
    active_avg_policy = None
    if active_policy_call_count > 0:
        active_avg_policy = active_policy_call_sum / float(active_policy_call_count)
    elif active_policy_values:
        active_avg_policy = sum(active_policy_values) / len(active_policy_values)
    active_avg_judge = (
        sum(active_judge_values) / len(active_judge_values)
        if active_judge_values
        else None
    )
    active_avg_grounding = (
        sum(active_grounding_values) / len(active_grounding_values)
        if active_grounding_values
        else None
    )
    avg_wall_time_per_task_seconds = (
        total_wall_seconds / task_count_with_wall if task_count_with_wall > 0 else None
    )
    # Percentiles for better ETA estimation. Completed-task wall time is the
    # least biased signal for remaining full-task duration; all-task wall time
    # can include active partial tasks and is kept as a fallback.
    wall_p50, wall_p90 = _wall_percentiles(all_task_wall_seconds)
    completed_wall_p50, completed_wall_p90 = _wall_percentiles(
        completed_task_wall_seconds
    )
    avg_completed_wall_time_per_task_seconds = (
        sum(completed_task_wall_seconds) / len(completed_task_wall_seconds)
        if completed_task_wall_seconds
        else None
    )

    avg_steps_per_task = (
        total_steps_all_tasks / num_tasks_with_steps
        if num_tasks_with_steps > 0
        else None
    )
    avg_completed_steps_per_task = (
        total_steps_completed_tasks / num_completed_tasks_with_steps
        if num_completed_tasks_with_steps > 0
        else None
    )
    gt_rollout_mismatch_state_percent = (
        (gt_rollout_mismatch_state_count / gt_rollout_total_state_count) * 100.0
        if gt_rollout_run and gt_rollout_total_state_count > 0
        else None
    )
    active_step_phase_values = [
        value
        for value in (active_avg_policy, active_avg_grounding, active_avg_judge)
        if value is not None
    ]
    avg_step_phase_values = [
        value
        for value in (
            avg_policy_time_per_step_seconds,
            avg_grounding_time_per_step_seconds,
            avg_judge_time_per_step_seconds,
        )
        if value is not None
    ]
    current_step_time_seconds = (
        active_avg_llm
        if active_avg_llm is not None
        else (sum(active_step_phase_values) if active_step_phase_values else None)
    )
    if current_step_time_seconds is None:
        current_step_time_seconds = (
            avg_llm_time_per_step_seconds
            if avg_llm_time_per_step_seconds is not None
            else (sum(avg_step_phase_values) if avg_step_phase_values else None)
        )

    # ETA wall time estimate: completed-task step count * current per-step time.
    active_wall_time_per_task_seconds = None
    eta_steps_per_task = (
        avg_completed_steps_per_task
        if avg_completed_steps_per_task is not None
        else avg_steps_per_task
    )
    if eta_steps_per_task and current_step_time_seconds:
        active_wall_time_per_task_seconds = (
            eta_steps_per_task * current_step_time_seconds
        )

    snapshot_gate_limit = snapshot_gate_limit_info()
    current_aws_instances = read_current_aws_instances(results_path, run_id)

    num_envs = None
    if model_args and isinstance(model_args, dict):
        raw = model_args.get("num_envs")
        if raw is not None:
            try:
                num_envs = (
                    int(raw) if isinstance(raw, (int, float)) else int(str(raw).strip())
                )
            except (TypeError, ValueError):
                pass

    task_completion_summary = summarize_run_task_completion(
        run_id=run_id,
        results_path=results_path,
        no_googledrive=no_googledrive,
    )
    total_tasks_for_run = task_completion_summary["total_tasks"]
    completed_tasks_for_run = task_completion_summary["completed_tasks"]
    failed_tasks_for_run = task_completion_summary["failed_tasks"]
    llm_inspected_tasks_for_run = task_completion_summary["llm_inspected_tasks"]
    llm_error_category_counts_for_run = task_completion_summary[
        "llm_error_category_counts"
    ]

    remaining_tasks_label = "Number of remaining tasks"
    active_vm_by_host = _count_active_vms_by_host(
        vm_results_path,
        active_set,
        model_args=model_args if isinstance(model_args, dict) else None,
    )
    monitor_host_info = _get_monitor_host_info()
    extra_host_infos = _get_extra_host_infos(
        model_args,
        monitor_host_info,
        active_vm_by_host=active_vm_by_host,
    )

    payload = {
        "num_envs": num_envs,
        "remaining_tasks_label": remaining_tasks_label,
        "total_tasks": total_tasks_for_run,
        "completed_tasks": completed_tasks_for_run,
        "llm_inspected_tasks": llm_inspected_tasks_for_run,
        "llm_inspected_total_tasks": failed_tasks_for_run,
        "llm_error_category_counts": llm_error_category_counts_for_run,
        "running_time": format_duration(running_seconds),
        "running_seconds": running_seconds,
        "wall_time": format_duration(total_wall_seconds),
        "wall_seconds": total_wall_seconds,
        "llm_time": format_duration(total_llm_seconds) if llm_seen else None,
        "llm_seconds": total_llm_seconds if llm_seen else None,
        "active_wall_time_per_task": format_duration(active_wall_time_per_task_seconds)
        if active_wall_time_per_task_seconds is not None
        else None,
        "active_wall_time_per_task_seconds": active_wall_time_per_task_seconds,
        "avg_wall_time_per_task": format_duration(avg_wall_time_per_task_seconds)
        if avg_wall_time_per_task_seconds is not None
        else None,
        "avg_wall_time_per_task_seconds": avg_wall_time_per_task_seconds,
        "wall_p50_seconds": wall_p50,
        "wall_p90_seconds": wall_p90,
        "tasks_with_wall_count": task_count_with_wall,
        "avg_completed_wall_time_per_task": format_duration(
            avg_completed_wall_time_per_task_seconds
        )
        if avg_completed_wall_time_per_task_seconds is not None
        else None,
        "avg_completed_wall_time_per_task_seconds": (
            avg_completed_wall_time_per_task_seconds
        ),
        "completed_wall_p50_seconds": completed_wall_p50,
        "completed_wall_p90_seconds": completed_wall_p90,
        "completed_tasks_with_wall_count": len(completed_task_wall_seconds),
        "eta_task_wall_seconds": round(
            _censored_mean_wall_seconds(
                completed_task_wall_seconds, active_task_wall_seconds
            ),
            1,
        )
        if completed_task_wall_seconds
        else None,
        "deferred_pending_task_count": int(
            context.get("deferred_pending_task_count") or 0
        ),
        # Per in-flight task: expected step wall still to go (ETA slot seed).
        "active_remaining_wall_seconds": [
            round(_mean_residual_wall_seconds(w, completed_task_wall_seconds), 1)
            for w in active_task_wall_seconds
        ]
        if completed_task_wall_seconds
        else None,
        "avg_proposed_actions": round(avg_proposed_actions, 2)
        if avg_proposed_actions is not None
        else None,
        "avg_steps_per_task": round(avg_steps_per_task, 2)
        if avg_steps_per_task is not None
        else None,
        "avg_completed_steps_per_task": round(avg_completed_steps_per_task, 2)
        if avg_completed_steps_per_task is not None
        else None,
        "completed_tasks_with_steps": num_completed_tasks_with_steps,
        "current_step_time": format_duration(current_step_time_seconds)
        if current_step_time_seconds is not None
        else None,
        "current_step_time_seconds": current_step_time_seconds,
        "avg_setup_time": format_duration(avg_setup_time_seconds)
        if avg_setup_time_seconds is not None
        else None,
        "avg_setup_time_seconds": avg_setup_time_seconds,
        "avg_setup_vm_reset_start": format_duration(
            avg_setup_timing_seconds["vm_reset_start"]
        )
        if avg_setup_timing_seconds["vm_reset_start"] is not None
        else None,
        "avg_setup_vm_reset_start_seconds": avg_setup_timing_seconds["vm_reset_start"],
        "avg_setup_task_setup": format_duration(avg_setup_timing_seconds["task_setup"])
        if avg_setup_timing_seconds["task_setup"] is not None
        else None,
        "avg_setup_task_setup_seconds": avg_setup_timing_seconds["task_setup"],
        "avg_setup_agent_prep": format_duration(avg_setup_timing_seconds["agent_prep"])
        if avg_setup_timing_seconds["agent_prep"] is not None
        else None,
        "avg_setup_agent_prep_seconds": avg_setup_timing_seconds["agent_prep"],
        # Preferred truthful name; keep avg_setup_agent_prep for old clients.
        "avg_setup_runner_prep": format_duration(avg_setup_timing_seconds["agent_prep"])
        if avg_setup_timing_seconds["agent_prep"] is not None
        else None,
        "avg_setup_runner_prep_seconds": avg_setup_timing_seconds["agent_prep"],
        "avg_post_task_time": format_duration(avg_post_task_time_seconds)
        if avg_post_task_time_seconds is not None
        else None,
        "avg_post_task_time_seconds": avg_post_task_time_seconds,
        "avg_snapshot_gate_wait": format_duration(avg_snapshot_gate_wait_seconds)
        if avg_snapshot_gate_wait_seconds is not None
        else None,
        "avg_snapshot_gate_wait_seconds": avg_snapshot_gate_wait_seconds,
        "snapshot_gate_wait_count": snapshot_gate_wait_count,
        "snapshot_gate_slot_wait_event_count": snapshot_gate_slot_wait_event_count,
        "snapshot_gate_max_concurrent": snapshot_gate_limit["max_concurrent"],
        "snapshot_gate_limit_env_var": snapshot_gate_limit["env_var"],
        "snapshot_gate_limit_label": snapshot_gate_limit["label"],
        "avg_post_task_sleep": format_duration(avg_post_task_timing_seconds["sleep"])
        if avg_post_task_timing_seconds["sleep"] is not None
        else None,
        "avg_post_task_sleep_seconds": avg_post_task_timing_seconds["sleep"],
        "avg_post_task_evaluate": format_duration(
            avg_post_task_timing_seconds["evaluate"]
        )
        if avg_post_task_timing_seconds["evaluate"] is not None
        else None,
        "avg_post_task_evaluate_seconds": avg_post_task_timing_seconds["evaluate"],
        "avg_post_task_recording": format_duration(
            avg_post_task_timing_seconds["recording"]
        )
        if avg_post_task_timing_seconds["recording"] is not None
        else None,
        "avg_post_task_recording_seconds": avg_post_task_timing_seconds["recording"],
        "avg_post_task_close": format_duration(avg_post_task_timing_seconds["close"])
        if avg_post_task_timing_seconds["close"] is not None
        else None,
        "avg_post_task_close_seconds": avg_post_task_timing_seconds["close"],
        "avg_llm_time_per_step": format_duration(avg_llm_time_per_step_seconds)
        if avg_llm_time_per_step_seconds is not None
        else None,
        "avg_llm_time_per_step_seconds": avg_llm_time_per_step_seconds,
        "avg_planner_time_per_step": format_duration(avg_planner_time_per_step_seconds)
        if avg_planner_time_per_step_seconds is not None
        else None,
        "avg_planner_time_per_step_seconds": avg_planner_time_per_step_seconds,
        "avg_policy_time_per_step": format_duration(avg_policy_time_per_step_seconds)
        if avg_policy_time_per_step_seconds is not None
        else None,
        "avg_policy_time_per_step_seconds": avg_policy_time_per_step_seconds,
        "avg_judge_time_per_step": format_duration(avg_judge_time_per_step_seconds)
        if avg_judge_time_per_step_seconds is not None
        else None,
        "avg_judge_time_per_step_seconds": avg_judge_time_per_step_seconds,
        "avg_planner_to_judge_per_step": format_duration(
            avg_planner_to_judge_per_step_seconds
        )
        if avg_planner_to_judge_per_step_seconds is not None
        else None,
        "avg_planner_to_judge_per_step_seconds": avg_planner_to_judge_per_step_seconds,
        "avg_grounding_time_per_step": format_duration(
            avg_grounding_time_per_step_seconds
        )
        if avg_grounding_time_per_step_seconds is not None
        else None,
        "avg_grounding_time_per_step_seconds": avg_grounding_time_per_step_seconds,
        "avg_rollout_time_per_step": format_duration(avg_rollout_time_per_step_seconds)
        if avg_rollout_time_per_step_seconds is not None
        else None,
        "avg_rollout_time_per_step_seconds": avg_rollout_time_per_step_seconds,
        "rollout_sub_breakdown": _rollout_sub_breakdown(
            _ROLLOUT_SUB_KEYS,
            rollout_sub_sums,
            rollout_sub_count,
            display_keys=_ROLLOUT_DISPLAY_KEYS,
            display_sums=rollout_display_sub_sums,
            display_count=rollout_display_sub_count,
            display_source_count=rollout_display_slowest_count,
            use_display_breakdown=parallel_rollout_run,
        ),
        "avg_settle_time_per_step_seconds": (
            round(combined_settle_sum / combined_settle_count, 2)
            if combined_settle_count > 0
            else None
        ),
        "gt_rollout_run": gt_rollout_run,
        "gt_rollout_total_states": (
            gt_rollout_total_state_count if gt_rollout_run else None
        ),
        "gt_rollout_mismatch_states": (
            gt_rollout_mismatch_state_count if gt_rollout_run else None
        ),
        "gt_rollout_mismatch_state_percent": (
            round(gt_rollout_mismatch_state_percent, 2)
            if gt_rollout_mismatch_state_percent is not None
            else None
        ),
        "parallel_rollout_run": parallel_rollout_run,
        "avg_ranker_time_per_step": format_duration(avg_ranker_time_per_step_seconds)
        if avg_ranker_time_per_step_seconds is not None
        else None,
        "avg_ranker_time_per_step_seconds": avg_ranker_time_per_step_seconds,
        "avg_retry_requests_per_task": round(avg_retry_requests_per_task, 2)
        if avg_retry_requests_per_task is not None
        else None,
        "avg_retries_per_step": round(avg_retry_requests_per_task, 2)
        if avg_retry_requests_per_task is not None
        else None,
        "avg_retry_time_per_step_by_phase": avg_retry_time_per_step_by_phase,
        "avg_retry_time_per_step_by_phase_seconds": (
            avg_retry_time_per_step_by_phase_seconds
        ),
        "retry_time_step_count": retry_time_step_count,
        "active_avg_llm_time_per_step": format_duration(active_avg_llm)
        if active_avg_llm is not None
        else None,
        "active_avg_llm_time_per_step_seconds": active_avg_llm,
        "active_avg_policy_time_per_step": format_duration(active_avg_policy)
        if active_avg_policy is not None
        else None,
        "active_avg_policy_time_per_step_seconds": active_avg_policy,
        "active_avg_judge_time_per_step": format_duration(active_avg_judge)
        if active_avg_judge is not None
        else None,
        "active_avg_judge_time_per_step_seconds": active_avg_judge,
        "active_avg_grounding_time_per_step": format_duration(active_avg_grounding)
        if active_avg_grounding is not None
        else None,
        "active_avg_grounding_time_per_step_seconds": active_avg_grounding,
        "avg_guest_mem_used_mb": avg_guest_mem_used_mb,
        "max_guest_mem_used_mb": max_guest_mem_used_mb,
        "total_llm_tokens": total_llm_tokens if tokens_seen else None,
        "current_aws_instances": current_aws_instances,
        "active_vm_count": len(active_set),
        "active_worker_vm_count": len(worker_active_set),
        "deferred_vm_count": len(deferred_set),
        "worker_phase_counts": get_worker_phase_counts(vm_results_path)
        if os.path.isdir(vm_results_path)
        else {},
        "worker_provider_counts": get_worker_provider_counts(vm_results_path)
        if os.path.isdir(vm_results_path)
        else {},
        "active_vm_by_host": active_vm_by_host,
        "monitor_host_info": monitor_host_info,
        "extra_host_infos": extra_host_infos,
        "autoscaler": _read_autoscaler_state(results_path),
        "latest_session_start_epoch": latest_session_start_epoch,
        "model_args": model_args if isinstance(model_args, dict) else {},
        "since_ts": since_ts if since_ts else None,
    }
    return payload, extra_host_infos
