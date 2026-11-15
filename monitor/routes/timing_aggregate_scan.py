"""Task-level timing scan helpers for /api/running-time-aggregate."""

import json
import os
from datetime import datetime

from state import TRAJ_SUMMARY_CACHE
from run_utils import get_currently_running_tasks, get_latest_run_path
from routes.route_helpers import _find_deferred_post_task_vms
from routes.timing_log_parsers import (
    _add_post_task_timing_sums,
    _add_setup_timing_sums,
    _count_retry_requests_from_runtime_log,
    _read_post_task_timing_from_runtime_log,
    _read_retry_time_by_phase_from_runtime_log,
    _read_setup_timing_from_runtime_log,
    _read_snapshot_gate_wait_from_runtime_log,
)
from routes.timing_metrics import (
    rollout_parallel_overhead_seconds,
    step_combined_settle_totals,
    step_effective_llm_seconds,
    step_effective_role_seconds,
    step_summary_judge_seconds,
    step_vllm_unavailable_wait_seconds,
)
from routes.timing_rollout_keys import (
    ROLLOUT_DISPLAY_KEYS as _ROLLOUT_DISPLAY_KEYS,
    ROLLOUT_STEP_LEVEL_DISPLAY_KEYS as _ROLLOUT_STEP_LEVEL_DISPLAY_KEYS,
    ROLLOUT_SUB_KEYS as _ROLLOUT_SUB_KEYS,
)
from routes.timing_summary_sidecar import (
    read_monitor_timing_summary,
    write_monitor_timing_summary,
)
from state1_mismatch import step_has_gt_rollout_mismatch

AGGREGATE_SCAN_CONTEXT_KEYS = (
    "active_grounding_values",
    "active_judge_values",
    "active_llm_values",
    "active_policy_call_count",
    "active_policy_call_sum",
    "active_policy_values",
    "active_set",
    "active_task_wall_seconds",
    "all_task_wall_seconds",
    "combined_settle_count",
    "combined_settle_sum",
    "completed_task_wall_seconds",
    "deferred_pending_task_count",
    "deferred_set",
    "earliest_time",
    "grounding_time_per_step_values",
    "gt_rollout_mismatch_state_count",
    "gt_rollout_total_state_count",
    "guest_mem_used_values",
    "judge_time_per_step_values",
    "latest_time",
    "llm_seen",
    "llm_time_per_step_values",
    "num_completed_tasks_with_steps",
    "num_tasks_with_post_task_time",
    "num_tasks_with_proposed_actions",
    "num_tasks_with_setup_time",
    "num_tasks_with_steps",
    "planner_time_per_step_values",
    "planner_to_judge_per_step_values",
    "policy_call_count",
    "policy_call_sum",
    "policy_time_per_step_values",
    "post_task_timing_counts",
    "post_task_timing_sums",
    "ranker_time_per_step_values",
    "retry_requests_per_task_values",
    "retry_time_by_phase_sums",
    "retry_time_step_count",
    "rollout_display_slowest_count",
    "rollout_display_sub_count",
    "rollout_display_sub_sums",
    "rollout_sub_count",
    "rollout_sub_sums",
    "rollout_time_per_step_values",
    "setup_timing_counts",
    "setup_timing_sums",
    "snapshot_gate_slot_wait_event_count",
    "snapshot_gate_wait_count",
    "snapshot_gate_wait_sum",
    "task_count_with_wall",
    "tokens_seen",
    "total_llm_seconds",
    "total_llm_tokens",
    "total_post_task_time",
    "total_proposed_actions",
    "total_setup_time",
    "total_steps_all_tasks",
    "total_steps_completed_tasks",
    "total_wall_seconds",
    "vm_results_path",
    "worker_active_set",
)


def _is_traj_step_state(step: dict) -> bool:
    if not isinstance(step, dict):
        return False
    try:
        return int(step.get("step_num") or 0) > 0
    except (TypeError, ValueError):
        return False


def _scan_gt_rollout_state_counts(traj_file: str) -> tuple[int, int]:
    total_states = 0
    mismatch_states = 0
    try:
        with open(traj_file, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    step = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if not _is_traj_step_state(step):
                    continue
                total_states += 1
                if step_has_gt_rollout_mismatch(step):
                    mismatch_states += 1
    except OSError:
        return 0, 0
    return total_states, mismatch_states


def _summary_gt_rollout_state_counts(summary: dict | None) -> tuple[int, int] | None:
    if not isinstance(summary, dict):
        return None
    total_states = summary.get("gt_rollout_total_state_count")
    mismatch_states = summary.get("gt_rollout_mismatch_state_count")
    if total_states is None or mismatch_states is None:
        return None
    try:
        total_states = int(total_states or 0)
        mismatch_states = int(mismatch_states or 0)
        step_count = int(summary.get("step_count") or 0)
    except (TypeError, ValueError):
        return None
    if total_states <= 0 and step_count > 0:
        return None
    return total_states, mismatch_states


def _task_has_completed_result(task_dir: str) -> bool:
    result_file = os.path.join(task_dir, "result.txt")
    if not os.path.isfile(result_file):
        return False
    try:
        with open(result_file, "r", encoding="utf-8", errors="replace") as rf:
            return rf.readline().strip().upper() != "ERROR"
    except OSError:
        return False


def scan_completed_gt_rollout_state_counts(results_path: str) -> tuple[int, int]:
    """Return (all completed-task step states, mismatch states) for one run."""
    total_states = 0
    mismatch_states = 0
    if not os.path.isdir(results_path):
        return 0, 0
    try:
        task_type_names = os.listdir(results_path)
    except OSError:
        return 0, 0
    for task_type in task_type_names:
        task_type_path = os.path.join(results_path, task_type)
        if not os.path.isdir(task_type_path) or task_type == "args.json":
            continue
        try:
            task_ids = os.listdir(task_type_path)
        except OSError:
            continue
        for task_id in task_ids:
            task_dir = os.path.join(task_type_path, task_id)
            if not os.path.isdir(task_dir) or not _task_has_completed_result(task_dir):
                continue
            traj_file = os.path.join(task_dir, "traj.jsonl")
            if not os.path.exists(traj_file):
                continue
            summary = read_monitor_timing_summary(
                task_dir, traj_file, allow_stale=False
            )
            counts = _summary_gt_rollout_state_counts(summary)
            if counts is None:
                counts = _scan_gt_rollout_state_counts(traj_file)
            total, mismatch = counts
            total_states += total
            mismatch_states += mismatch
    return total_states, mismatch_states


def scan_aggregate_task_timings(
    *,
    results_path: str,
    run_id: str | None,
    since_ts: float,
    model_args,
    overlap_post_task_enabled: bool,
    rwom_run: bool,
    gt_rollout_run: bool,
    worker_active_set_override: set | None = None,
    deferred_set_override: set | None = None,
) -> dict:
    earliest_time = None
    latest_time = None
    total_wall_seconds = 0.0
    all_task_wall_seconds = []
    total_llm_seconds = 0.0
    llm_seen = False
    total_proposed_actions = 0.0
    total_setup_time = 0.0
    total_post_task_time = 0.0
    snapshot_gate_wait_sum = 0.0
    snapshot_gate_wait_count = 0
    snapshot_gate_slot_wait_event_count = 0
    post_task_timing_sums = {
        "sleep": 0.0,
        "evaluate": 0.0,
        "recording": 0.0,
        "close": 0.0,
    }
    post_task_timing_counts = {
        "sleep": 0,
        "evaluate": 0,
        "recording": 0,
        "close": 0,
    }
    setup_timing_sums = {
        "vm_reset_start": 0.0,
        "task_setup": 0.0,
        "agent_prep": 0.0,
    }
    setup_timing_counts = {
        "vm_reset_start": 0,
        "task_setup": 0,
        "agent_prep": 0,
    }
    num_tasks_with_proposed_actions = 0
    num_tasks_with_setup_time = 0
    num_tasks_with_post_task_time = 0
    total_llm_tokens = 0
    tokens_seen = False
    llm_time_per_step_values = []
    planner_time_per_step_values = []
    policy_time_per_step_values = []
    judge_time_per_step_values = []
    planner_to_judge_per_step_values = []
    grounding_time_per_step_values = []
    rollout_time_per_step_values = []
    policy_call_sum = 0.0
    policy_call_count = 0
    rollout_sub_sums = {k: 0.0 for k in _ROLLOUT_SUB_KEYS}
    rollout_sub_count = 0
    rollout_display_sub_sums = {k: 0.0 for k in _ROLLOUT_DISPLAY_KEYS}
    rollout_display_sub_count = 0
    rollout_display_slowest_count = 0
    # Avg settle per event: (Σmain + Σui_total) / (n_main_events + K*n_rollout_steps).
    combined_settle_sum = 0.0
    combined_settle_count = 0
    ranker_time_per_step_values = []
    retry_requests_per_task_values = []
    retry_time_by_phase_sums = {
        "policy": 0.0,
        "grounding": 0.0,
        "judge": 0.0,
    }
    retry_time_step_count = 0
    guest_mem_used_values = []  # per-task peak guest used RAM (MB)
    task_count_with_wall = 0
    completed_task_wall_seconds = []
    # Elapsed step wall of tasks a worker is running now (ETA credits them).
    active_task_wall_seconds = []
    # Deferred post-task VMs whose task has no result yet (ETA: owes post only).
    deferred_pending_task_count = 0
    total_steps_all_tasks = 0
    num_tasks_with_steps = 0
    total_steps_completed_tasks = 0
    num_completed_tasks_with_steps = 0
    gt_rollout_total_state_count = 0
    gt_rollout_mismatch_state_count = 0

    # Active-task-only timing (for "current VM" averages)
    vm_results_path = results_path
    if not run_id:
        latest_run_path = get_latest_run_path(results_path)
        if latest_run_path:
            vm_results_path = latest_run_path
    if worker_active_set_override is not None:
        worker_active_set = set(worker_active_set_override)
        deferred_set = set(deferred_set_override or set())
    else:
        worker_active_set = (
            get_currently_running_tasks(vm_results_path)
            if os.path.isdir(vm_results_path)
            else set()
        )
        deferred_set = set()
        if overlap_post_task_enabled and os.path.isdir(vm_results_path):
            deferred_set = _find_deferred_post_task_vms(
                vm_results_path, worker_active_set
            )
    active_set = worker_active_set | deferred_set
    active_policy_values = []
    active_judge_values = []
    active_grounding_values = []
    active_llm_values = []
    active_policy_call_sum = 0.0
    active_policy_call_count = 0

    try:
        for task_type in os.listdir(results_path):
            task_type_path = os.path.join(results_path, task_type)
            if not os.path.isdir(task_type_path) or task_type == "args.json":
                continue
            for task_id in os.listdir(task_type_path):
                task_dir = os.path.join(task_type_path, task_id)
                if not os.path.isdir(task_dir):
                    continue
                traj_file = os.path.join(task_dir, "traj.jsonl")
                if not os.path.exists(traj_file):
                    continue

                _result_file = os.path.join(task_dir, "result.txt")
                _task_is_completed = os.path.isfile(_result_file)
                # ERROR marker (CAPTCHA/verification) = not completed
                if _task_is_completed:
                    try:
                        with open(_result_file, "r") as _rf:
                            if _rf.readline().strip().upper() == "ERROR":
                                _task_is_completed = False
                    except Exception:
                        pass

                _task_key = (task_type, task_id)
                if _task_key in deferred_set and not _task_is_completed:
                    deferred_pending_task_count += 1
                _sidecar_ts = read_monitor_timing_summary(
                    task_dir,
                    traj_file,
                    # For live workers, a slightly stale summary is preferable to
                    # blocking the monitor on a large active traj.jsonl read. Newer
                    # runners refresh this sidecar after every appended step.
                    allow_stale=(not _task_is_completed and _task_key in active_set),
                )
                if (
                    _sidecar_ts is not None
                    and _task_is_completed
                    and _sidecar_ts.get("step_count")
                    and _sidecar_ts.get("wall_seconds") is None
                ):
                    # Older monitor scans voided wall_seconds on completed trajs
                    # (trailing post_task_time_s line); rescan once to repair.
                    _sidecar_ts = None
                if _sidecar_ts is not None:
                    _sidecar_ts = dict(_sidecar_ts)
                    _sidecar_ts["_monitor_summary_sidecar"] = True

                _cached_ts = (
                    TRAJ_SUMMARY_CACHE.get(task_dir) if _task_is_completed else None
                )
                if _cached_ts is None:
                    _cached_ts = _sidecar_ts
                if gt_rollout_run and _task_is_completed:
                    gt_counts = _summary_gt_rollout_state_counts(_cached_ts)
                    if gt_counts is None:
                        gt_counts = _scan_gt_rollout_state_counts(traj_file)
                    gt_state_count, gt_mismatch_count = gt_counts
                    gt_rollout_total_state_count += gt_state_count
                    gt_rollout_mismatch_state_count += gt_mismatch_count

                try:
                    file_mtime = os.path.getmtime(traj_file)
                    file_ctime = os.path.getctime(traj_file)
                    # Skip tasks created before the 'since' filter
                    if since_ts and file_ctime < since_ts:
                        continue
                    earliest_time = (
                        file_ctime
                        if earliest_time is None
                        else min(earliest_time, file_ctime)
                    )
                    latest_time = (
                        file_mtime
                        if latest_time is None
                        else max(latest_time, file_mtime)
                    )
                except Exception:
                    pass

                if _cached_ts is not None:
                    ts = _cached_ts
                    _from_sidecar = bool(ts.get("_monitor_summary_sidecar"))
                    if ts.get("llm_seen"):
                        llm_seen = True
                        total_llm_seconds += ts["llm_seconds"]
                    if ts.get("tokens_seen"):
                        tokens_seen = True
                        total_llm_tokens += ts["total_tokens"]
                    if ts["step_count"] > 0:
                        total_steps_all_tasks += ts["step_count"]
                        num_tasks_with_steps += 1
                        if _task_is_completed:
                            total_steps_completed_tasks += ts["step_count"]
                            num_completed_tasks_with_steps += 1
                    if ts.get("proposed_actions_count", 0) > 0:
                        total_proposed_actions += (
                            ts["proposed_actions_sum"] / ts["proposed_actions_count"]
                        )
                        num_tasks_with_proposed_actions += 1
                    if ts.get("setup_time") is not None:
                        total_setup_time += ts["setup_time"]
                        num_tasks_with_setup_time += 1
                    _ts_setup_timing = ts.get("setup_timing")
                    if (
                        not _from_sidecar
                        and _ts_setup_timing is None
                        and ts.get("setup_time") is not None
                    ):
                        _ts_setup_timing = _read_setup_timing_from_runtime_log(
                            task_dir, ts.get("setup_time")
                        )
                        if _ts_setup_timing is not None:
                            ts["setup_timing"] = _ts_setup_timing
                    _add_setup_timing_sums(
                        _ts_setup_timing,
                        ts.get("setup_time"),
                        setup_timing_sums,
                        setup_timing_counts,
                    )
                    _ts_post = ts.get("post_task_time")
                    _ts_post_timing = ts.get("post_task_timing")
                    if not _from_sidecar and _ts_post_timing is None:
                        _ts_post_timing = _read_post_task_timing_from_runtime_log(
                            task_dir
                        )
                        if _ts_post_timing is not None:
                            ts["post_task_timing"] = _ts_post_timing
                    if _ts_post is None:
                        _ts_post = (
                            _ts_post_timing.get("total")
                            if isinstance(_ts_post_timing, dict)
                            else None
                        )
                    if _ts_post is not None:
                        total_post_task_time += _ts_post
                        num_tasks_with_post_task_time += 1
                    _add_post_task_timing_sums(
                        _ts_post_timing,
                        post_task_timing_sums,
                        post_task_timing_counts,
                    )
                    if not _from_sidecar and "snapshot_gate_wait_count" not in ts:
                        _ts_snapshot_wait = _read_snapshot_gate_wait_from_runtime_log(
                            task_dir
                        )
                        ts["snapshot_gate_wait_sum"] = _ts_snapshot_wait["wait_sum"]
                        ts["snapshot_gate_wait_count"] = _ts_snapshot_wait["wait_count"]
                        ts["snapshot_gate_slot_wait_event_count"] = _ts_snapshot_wait[
                            "slot_wait_event_count"
                        ]
                    _ts_snapshot_wait_count = int(
                        ts.get("snapshot_gate_wait_count") or 0
                    )
                    if _ts_snapshot_wait_count > 0:
                        snapshot_gate_wait_sum += float(
                            ts.get("snapshot_gate_wait_sum", 0.0) or 0.0
                        )
                        snapshot_gate_wait_count += _ts_snapshot_wait_count
                    snapshot_gate_slot_wait_event_count += int(
                        ts.get("snapshot_gate_slot_wait_event_count") or 0
                    )
                    if ts.get("llm_seen") and ts["step_count"] > 0:
                        llm_time_per_step_values.append(
                            ts["llm_seconds"] / float(ts["step_count"])
                        )
                    if ts.get("planner_seen") and ts["step_count"] > 0:
                        planner_time_per_step_values.append(
                            ts["planner_seconds"] / float(ts["step_count"])
                        )
                    if ts.get("policy_call_count", 0) > 0:
                        policy_call_sum += float(ts.get("policy_call_sum", 0.0) or 0.0)
                        policy_call_count += int(ts.get("policy_call_count", 0) or 0)
                        policy_time_per_step_values.append(
                            ts["policy_call_sum"] / float(ts["policy_call_count"])
                        )
                    if ts.get("judge_call_count", 0) > 0:
                        judge_time_per_step_values.append(
                            ts["judge_call_sum"] / float(ts["judge_call_count"])
                        )
                    if ts.get("planner_to_judge_count", 0) > 0:
                        planner_to_judge_per_step_values.append(
                            ts["planner_to_judge_sum"]
                            / float(ts["planner_to_judge_count"])
                        )
                    if ts.get("grounding_call_count", 0) > 0:
                        grounding_time_per_step_values.append(
                            ts["grounding_call_sum"] / float(ts["grounding_call_count"])
                        )
                    if ts.get("rollout_call_count", 0) > 0:
                        rollout_time_per_step_values.append(
                            ts["rollout_call_sum"] / float(ts["rollout_call_count"])
                        )
                    _ts_rsc = ts.get("rollout_sub_count", 0)
                    if _ts_rsc > 0:
                        rollout_sub_count += _ts_rsc
                        _ts_rss = ts.get("rollout_sub_sums", {})
                        for _sk in _ROLLOUT_SUB_KEYS:
                            _value = _ts_rss.get(_sk)
                            if _sk == "state0_wait_s" and _value is None:
                                _value = _ts_rss.get("state0_capture_s", 0.0)
                            rollout_sub_sums[_sk] += float(_value or 0.0)
                    _ts_rdsc = ts.get("rollout_display_sub_count", 0)
                    if _ts_rdsc > 0:
                        rollout_display_sub_count += _ts_rdsc
                        _ts_rdss = ts.get("rollout_display_sub_sums", {})
                        for _sk in _ROLLOUT_DISPLAY_KEYS:
                            _value = _ts_rdss.get(_sk)
                            if _sk == "state0_wait_s" and _value is None:
                                _value = _ts_rdss.get("state0_capture_s", 0.0)
                            rollout_display_sub_sums[_sk] += float(_value or 0.0)
                    rollout_display_slowest_count += int(
                        ts.get("rollout_display_slowest_count", 0) or 0
                    )
                    _ts_csc = ts.get("combined_settle_count", 0)
                    if _ts_csc > 0:
                        combined_settle_count += _ts_csc
                        combined_settle_sum += float(ts.get("combined_settle_sum", 0.0))
                    if ts.get("ranker_call_count", 0) > 0:
                        ranker_time_per_step_values.append(
                            ts["ranker_call_sum"] / float(ts["ranker_call_count"])
                        )
                    retry_total = ts.get("retry_requests_total")
                    if retry_total is None and "retries_sum" in ts:
                        retry_total = ts.get("retries_sum")
                    if retry_total is not None:
                        try:
                            retry_requests_per_task_values.append(float(retry_total))
                        except Exception:
                            pass
                    if not _from_sidecar and "retry_time_by_phase" not in ts:
                        ts["retry_time_by_phase"] = (
                            _read_retry_time_by_phase_from_runtime_log(task_dir)
                        )
                    if ts["step_count"] > 0:
                        retry_time_step_count += ts["step_count"]
                        _ts_retry_time_by_phase = ts.get("retry_time_by_phase", {})
                        for _phase in retry_time_by_phase_sums:
                            retry_time_by_phase_sums[_phase] += float(
                                _ts_retry_time_by_phase.get(_phase, 0.0) or 0.0
                            )
                    if ts.get("guest_mem_used_max") is not None:
                        guest_mem_used_values.append(ts["guest_mem_used_max"])
                    if ts.get("wall_seconds") is not None:
                        total_wall_seconds += ts["wall_seconds"]
                        all_task_wall_seconds.append(ts["wall_seconds"])
                        if _task_is_completed:
                            completed_task_wall_seconds.append(ts["wall_seconds"])
                        elif _task_key in worker_active_set:
                            active_task_wall_seconds.append(ts["wall_seconds"])
                        task_count_with_wall += 1
                    if _task_key in active_set:
                        if ts.get("llm_seen") and ts["step_count"] > 0:
                            active_llm_values.append(
                                ts["llm_seconds"] / float(ts["step_count"])
                            )
                        if ts.get("policy_call_count", 0) > 0:
                            active_policy_call_sum += float(
                                ts.get("policy_call_sum", 0.0) or 0.0
                            )
                            active_policy_call_count += int(
                                ts.get("policy_call_count", 0) or 0
                            )
                            active_policy_values.append(
                                ts["policy_call_sum"] / float(ts["policy_call_count"])
                            )
                        if ts.get("judge_call_count", 0) > 0:
                            active_judge_values.append(
                                ts["judge_call_sum"] / float(ts["judge_call_count"])
                            )
                        if ts.get("grounding_call_count", 0) > 0:
                            active_grounding_values.append(
                                ts["grounding_call_sum"]
                                / float(ts["grounding_call_count"])
                            )
                    continue

                first_line = None
                task_first_action_ts = None
                task_last_action_ts = None
                task_proposed_actions_sum = 0.0
                task_proposed_actions_count = 0
                task_setup_time = None
                task_setup_timing = None
                task_post_task_time = None
                task_post_task_timing = None
                task_llm_seconds = 0.0
                task_llm_seen = False
                task_planner_seconds = 0.0
                task_planner_seen = False
                task_policy_call_sum = 0.0
                task_policy_call_count = 0
                task_judge_call_sum = 0.0
                task_judge_call_count = 0
                task_planner_to_judge_sum = 0.0
                task_planner_to_judge_count = 0
                task_grounding_call_sum = 0.0
                task_grounding_call_count = 0
                task_rollout_call_sum = 0.0
                task_rollout_call_count = 0
                task_rollout_sub_sums = {k: 0.0 for k in _ROLLOUT_SUB_KEYS}
                task_rollout_sub_count = 0
                task_rollout_display_sub_sums = {k: 0.0 for k in _ROLLOUT_DISPLAY_KEYS}
                task_rollout_display_sub_count = 0
                task_rollout_display_slowest_count = 0
                task_combined_settle_sum = 0.0
                task_combined_settle_count = 0
                task_ranker_call_sum = 0.0
                task_ranker_call_count = 0
                task_retry_requests_total = 0.0
                task_retry_metric_seen = False
                task_guest_mem_used_max = None
                task_step_count = 0
                task_gt_rollout_total_state_count = 0
                task_gt_rollout_mismatch_state_count = 0
                task_wall_vllm_unavailable_wait_s = 0.0
                task_seen_first_action_timestamp = False
                task_total_tokens = 0
                task_tokens_seen = False
                try:
                    with open(traj_file, "r") as f:
                        for ln in f:
                            ln = ln.strip()
                            if not ln:
                                continue
                            if first_line is None:
                                first_line = ln
                            try:
                                step = json.loads(ln)
                                step_num = step.get("step_num")
                                if step_num is not None:
                                    try:
                                        task_step_count = max(
                                            task_step_count, int(step_num)
                                        )
                                    except Exception:
                                        pass
                                    if step.get("action_timestamp"):
                                        # Wall spans first..last timestamped step
                                        # (trailing post-task/error lines have none).
                                        task_last_action_ts = step["action_timestamp"]
                                        if task_first_action_ts is None:
                                            task_first_action_ts = task_last_action_ts
                                        if task_seen_first_action_timestamp:
                                            task_wall_vllm_unavailable_wait_s += (
                                                step_vllm_unavailable_wait_seconds(step)
                                            )
                                        else:
                                            task_seen_first_action_timestamp = True
                                    if gt_rollout_run and _is_traj_step_state(step):
                                        task_gt_rollout_total_state_count += 1
                                        if step_has_gt_rollout_mismatch(step):
                                            task_gt_rollout_mismatch_state_count += 1
                                if "llm_runtime_s" in step:
                                    llm_seen = True
                                    task_llm_seen = True
                                    llm_s = step_effective_llm_seconds(step) or 0.0
                                    total_llm_seconds += llm_s
                                    task_llm_seconds += llm_s
                                if "planner_runtime_s" in step:
                                    task_planner_seen = True
                                    try:
                                        planner_s = float(
                                            step.get("planner_runtime_s") or 0.0
                                        )
                                    except Exception:
                                        planner_s = 0.0
                                    task_planner_seconds += planner_s
                                policy_call_key = "policy_call_s"
                                if step.get(policy_call_key) is None:
                                    policy_call_key = "planner_call_s"
                                policy_call_s = step_effective_role_seconds(
                                    step,
                                    policy_call_key,
                                    role="policy",
                                )
                                if policy_call_s is not None:
                                    task_policy_call_sum += policy_call_s
                                    task_policy_call_count += 1
                                judge_call_s = step_summary_judge_seconds(
                                    step,
                                    rwom_run=rwom_run,
                                    gt_rollout_run=gt_rollout_run,
                                )
                                if judge_call_s is not None:
                                    task_judge_call_sum += judge_call_s
                                    task_judge_call_count += 1
                                if (
                                    "planner_to_judge_s" in step
                                    and step.get("planner_to_judge_s") is not None
                                ):
                                    try:
                                        task_planner_to_judge_sum += float(
                                            step.get("planner_to_judge_s") or 0.0
                                        )
                                        task_planner_to_judge_count += 1
                                    except Exception:
                                        pass
                                if (
                                    "grounding_call_s" in step
                                    and step.get("grounding_call_s") is not None
                                ):
                                    grounding_call_s = step_effective_role_seconds(
                                        step,
                                        "grounding_call_s",
                                        role="grounding",
                                    )
                                    if grounding_call_s is not None:
                                        task_grounding_call_sum += grounding_call_s
                                        task_grounding_call_count += 1
                                if (
                                    "rollout_call_s" in step
                                    and step.get("rollout_call_s") is not None
                                ):
                                    try:
                                        task_rollout_call_sum += float(
                                            step.get("rollout_call_s") or 0.0
                                        )
                                        task_rollout_call_count += 1
                                    except Exception:
                                        pass
                                # GT rollout sub-phase timing
                                _rst = step.get("rollout_sub_timings")
                                if isinstance(_rst, dict):
                                    task_rollout_sub_count += 1
                                    for _sk in _ROLLOUT_SUB_KEYS:
                                        try:
                                            if _sk == "parallel_overhead_s":
                                                value = (
                                                    rollout_parallel_overhead_seconds(
                                                        _rst
                                                    )
                                                )
                                            elif _sk == "state0_wait_s":
                                                value = _rst.get(
                                                    _sk,
                                                    _rst.get("state0_capture_s"),
                                                )
                                            else:
                                                value = float(_rst.get(_sk) or 0.0)
                                            task_rollout_sub_sums[_sk] += float(
                                                value or 0.0
                                            )
                                        except Exception:
                                            pass
                                    _use_display = (
                                        _rst.get("display_timing_source")
                                        == "slowest_candidate"
                                    )
                                    if _use_display:
                                        task_rollout_display_slowest_count += 1
                                    task_rollout_display_sub_count += 1
                                    for _sk in _ROLLOUT_DISPLAY_KEYS:
                                        try:
                                            if _sk == "parallel_overhead_s":
                                                value = (
                                                    rollout_parallel_overhead_seconds(
                                                        _rst
                                                    )
                                                )
                                            elif _sk == "state0_wait_s":
                                                if _use_display:
                                                    value = _rst.get(
                                                        "display_state0_wait_s",
                                                        _rst.get(
                                                            "display_state0_capture_s",
                                                            _rst.get(
                                                                "state0_wait_s",
                                                                _rst.get(
                                                                    "state0_capture_s"
                                                                ),
                                                            ),
                                                        ),
                                                    )
                                                else:
                                                    value = _rst.get(
                                                        "state0_wait_s",
                                                        _rst.get("state0_capture_s"),
                                                    )
                                            elif (
                                                _use_display
                                                and _sk
                                                not in _ROLLOUT_STEP_LEVEL_DISPLAY_KEYS
                                            ):
                                                value = _rst.get(f"display_{_sk}")
                                            else:
                                                value = _rst.get(_sk)
                                            task_rollout_display_sub_sums[_sk] += float(
                                                value or 0.0
                                            )
                                        except Exception:
                                            pass
                                # Avg settle per event: 1 main VM event plus
                                # one event per executed GT-rollout horizon step.
                                _settle_total_s, _settle_events = (
                                    step_combined_settle_totals(
                                        step,
                                        model_args=model_args,
                                    )
                                )
                                if _settle_events > 0:
                                    task_combined_settle_sum += _settle_total_s
                                    task_combined_settle_count += _settle_events
                                if (
                                    "ranker_call_s" in step
                                    and step.get("ranker_call_s") is not None
                                ):
                                    try:
                                        task_ranker_call_sum += float(
                                            step.get("ranker_call_s") or 0.0
                                        )
                                        task_ranker_call_count += 1
                                    except Exception:
                                        pass
                                if (
                                    "step_retries" in step
                                    and step.get("step_retries") is not None
                                ):
                                    try:
                                        task_retry_requests_total += float(
                                            step.get("step_retries") or 0.0
                                        )
                                        task_retry_metric_seen = True
                                    except Exception:
                                        pass
                                if (
                                    "total_tokens" in step
                                    and step.get("total_tokens") is not None
                                ):
                                    tokens_seen = True
                                    task_tokens_seen = True
                                    try:
                                        _t = int(step.get("total_tokens", 0))
                                        total_llm_tokens += _t
                                        task_total_tokens += _t
                                    except Exception:
                                        pass
                                if (
                                    "num_proposed_actions" in step
                                    and step.get("num_proposed_actions") is not None
                                ):
                                    try:
                                        task_proposed_actions_sum += float(
                                            step.get("num_proposed_actions") or 0.0
                                        )
                                        task_proposed_actions_count += 1
                                    except Exception:
                                        pass
                                if (
                                    "guest_mem_used_mb" in step
                                    and step.get("guest_mem_used_mb") is not None
                                ):
                                    try:
                                        v = float(step["guest_mem_used_mb"])
                                        if (
                                            task_guest_mem_used_max is None
                                            or v > task_guest_mem_used_max
                                        ):
                                            task_guest_mem_used_max = v
                                    except Exception:
                                        pass
                                if (
                                    (step_num == 1 or step_num == "1")
                                    and "setup_time_s" in step
                                    and task_setup_time is None
                                ):
                                    try:
                                        task_setup_time = float(
                                            step.get("setup_time_s") or 0.0
                                        )
                                    except Exception:
                                        pass
                                if (
                                    (step_num == 1 or step_num == "1")
                                    and "setup_timing_s" in step
                                    and task_setup_timing is None
                                ):
                                    setup_timing = step.get("setup_timing_s")
                                    if isinstance(setup_timing, dict):
                                        task_setup_timing = setup_timing
                                if (
                                    "post_task_time_s" in step
                                    and task_post_task_time is None
                                ):
                                    try:
                                        task_post_task_time = float(
                                            step.get("post_task_time_s") or 0.0
                                        )
                                    except Exception:
                                        pass
                            except Exception:
                                continue
                except Exception:
                    continue

                if task_step_count > 0:
                    total_steps_all_tasks += task_step_count
                    num_tasks_with_steps += 1
                    if _task_is_completed:
                        total_steps_completed_tasks += task_step_count
                        num_completed_tasks_with_steps += 1
                if task_proposed_actions_count > 0:
                    task_avg_proposed = (
                        task_proposed_actions_sum / task_proposed_actions_count
                    )
                    total_proposed_actions += task_avg_proposed
                    num_tasks_with_proposed_actions += 1
                if task_setup_time is not None:
                    total_setup_time += task_setup_time
                    num_tasks_with_setup_time += 1
                if task_setup_timing is None and task_setup_time is not None:
                    task_setup_timing = _read_setup_timing_from_runtime_log(
                        task_dir, task_setup_time
                    )
                _add_setup_timing_sums(
                    task_setup_timing,
                    task_setup_time,
                    setup_timing_sums,
                    setup_timing_counts,
                )
                task_post_task_timing = _read_post_task_timing_from_runtime_log(
                    task_dir
                )
                if task_post_task_time is None:
                    task_post_task_time = (
                        task_post_task_timing.get("total")
                        if isinstance(task_post_task_timing, dict)
                        else None
                    )
                if task_post_task_time is not None:
                    total_post_task_time += task_post_task_time
                    num_tasks_with_post_task_time += 1
                _add_post_task_timing_sums(
                    task_post_task_timing,
                    post_task_timing_sums,
                    post_task_timing_counts,
                )
                task_snapshot_gate_wait = _read_snapshot_gate_wait_from_runtime_log(
                    task_dir
                )
                task_snapshot_gate_wait_sum = float(
                    task_snapshot_gate_wait.get("wait_sum", 0.0) or 0.0
                )
                task_snapshot_gate_wait_count = int(
                    task_snapshot_gate_wait.get("wait_count", 0) or 0
                )
                task_snapshot_gate_slot_wait_event_count = int(
                    task_snapshot_gate_wait.get("slot_wait_event_count", 0) or 0
                )
                if task_snapshot_gate_wait_count > 0:
                    snapshot_gate_wait_sum += task_snapshot_gate_wait_sum
                    snapshot_gate_wait_count += task_snapshot_gate_wait_count
                snapshot_gate_slot_wait_event_count += (
                    task_snapshot_gate_slot_wait_event_count
                )

                if task_llm_seen and task_step_count > 0:
                    llm_time_per_step_values.append(
                        task_llm_seconds / float(task_step_count)
                    )
                if task_planner_seen and task_step_count > 0:
                    planner_time_per_step_values.append(
                        task_planner_seconds / float(task_step_count)
                    )
                if task_policy_call_count > 0:
                    policy_call_sum += task_policy_call_sum
                    policy_call_count += task_policy_call_count
                    policy_time_per_step_values.append(
                        task_policy_call_sum / float(task_policy_call_count)
                    )
                if task_judge_call_count > 0:
                    judge_time_per_step_values.append(
                        task_judge_call_sum / float(task_judge_call_count)
                    )
                if task_planner_to_judge_count > 0:
                    planner_to_judge_per_step_values.append(
                        task_planner_to_judge_sum / float(task_planner_to_judge_count)
                    )
                if task_grounding_call_count > 0:
                    grounding_time_per_step_values.append(
                        task_grounding_call_sum / float(task_grounding_call_count)
                    )
                if task_rollout_call_count > 0:
                    rollout_time_per_step_values.append(
                        task_rollout_call_sum / float(task_rollout_call_count)
                    )
                if task_rollout_sub_count > 0:
                    rollout_sub_count += task_rollout_sub_count
                    for _sk in _ROLLOUT_SUB_KEYS:
                        rollout_sub_sums[_sk] += task_rollout_sub_sums[_sk]
                if task_rollout_display_sub_count > 0:
                    rollout_display_sub_count += task_rollout_display_sub_count
                    rollout_display_slowest_count += task_rollout_display_slowest_count
                    for _sk in _ROLLOUT_DISPLAY_KEYS:
                        rollout_display_sub_sums[_sk] += task_rollout_display_sub_sums[
                            _sk
                        ]
                if task_combined_settle_count > 0:
                    combined_settle_sum += task_combined_settle_sum
                    combined_settle_count += task_combined_settle_count
                if task_ranker_call_count > 0:
                    ranker_time_per_step_values.append(
                        task_ranker_call_sum / float(task_ranker_call_count)
                    )
                if not task_retry_metric_seen:
                    task_retry_requests_total = _count_retry_requests_from_runtime_log(
                        task_dir
                    )
                retry_requests_per_task_values.append(task_retry_requests_total)
                task_retry_time_by_phase = _read_retry_time_by_phase_from_runtime_log(
                    task_dir
                )
                if task_step_count > 0:
                    retry_time_step_count += task_step_count
                    for _phase in retry_time_by_phase_sums:
                        retry_time_by_phase_sums[_phase] += float(
                            task_retry_time_by_phase.get(_phase, 0.0) or 0.0
                        )
                if task_guest_mem_used_max is not None:
                    guest_mem_used_values.append(task_guest_mem_used_max)

                # Collect active-task-only timing
                if (task_type, task_id) in active_set:
                    if task_llm_seen and task_step_count > 0:
                        active_llm_values.append(
                            task_llm_seconds / float(task_step_count)
                        )
                    if task_policy_call_count > 0:
                        active_policy_call_sum += task_policy_call_sum
                        active_policy_call_count += task_policy_call_count
                        active_policy_values.append(
                            task_policy_call_sum / float(task_policy_call_count)
                        )
                    if task_judge_call_count > 0:
                        active_judge_values.append(
                            task_judge_call_sum / float(task_judge_call_count)
                        )
                    if task_grounding_call_count > 0:
                        active_grounding_values.append(
                            task_grounding_call_sum / float(task_grounding_call_count)
                        )

                _task_wall_seconds = None
                if task_first_action_ts and task_last_action_ts:
                    try:
                        first_ts, last_ts = task_first_action_ts, task_last_action_ts
                        if first_ts and last_ts:
                            first_dt = datetime.strptime(first_ts, "%Y%m%d@%H%M%S")
                            last_dt = datetime.strptime(last_ts, "%Y%m%d@%H%M%S")
                            wall = max(0.0, (last_dt - first_dt).total_seconds())
                            wall = max(
                                0.0,
                                wall - task_wall_vllm_unavailable_wait_s,
                            )
                            total_wall_seconds += wall
                            all_task_wall_seconds.append(wall)
                            if _task_is_completed:
                                completed_task_wall_seconds.append(wall)
                            elif _task_key in worker_active_set:
                                active_task_wall_seconds.append(wall)
                            task_count_with_wall += 1
                            _task_wall_seconds = wall
                    except Exception:
                        pass

                task_summary = {
                    "llm_seen": task_llm_seen,
                    "llm_seconds": task_llm_seconds,
                    "tokens_seen": task_tokens_seen,
                    "total_tokens": task_total_tokens,
                    "step_count": task_step_count,
                    "gt_rollout_total_state_count": (task_gt_rollout_total_state_count),
                    "gt_rollout_mismatch_state_count": (
                        task_gt_rollout_mismatch_state_count
                    ),
                    "proposed_actions_sum": task_proposed_actions_sum,
                    "proposed_actions_count": task_proposed_actions_count,
                    "setup_time": task_setup_time,
                    "setup_timing": task_setup_timing,
                    "post_task_time": task_post_task_time,
                    "post_task_timing": task_post_task_timing,
                    "snapshot_gate_wait_sum": task_snapshot_gate_wait_sum,
                    "snapshot_gate_wait_count": task_snapshot_gate_wait_count,
                    "snapshot_gate_slot_wait_event_count": (
                        task_snapshot_gate_slot_wait_event_count
                    ),
                    "planner_seen": task_planner_seen,
                    "planner_seconds": task_planner_seconds,
                    "policy_call_sum": task_policy_call_sum,
                    "policy_call_count": task_policy_call_count,
                    "judge_call_sum": task_judge_call_sum,
                    "judge_call_count": task_judge_call_count,
                    "planner_to_judge_sum": task_planner_to_judge_sum,
                    "planner_to_judge_count": task_planner_to_judge_count,
                    "grounding_call_sum": task_grounding_call_sum,
                    "grounding_call_count": task_grounding_call_count,
                    "rollout_call_sum": task_rollout_call_sum,
                    "rollout_call_count": task_rollout_call_count,
                    "rollout_sub_count": task_rollout_sub_count,
                    "rollout_sub_sums": dict(task_rollout_sub_sums),
                    "rollout_display_sub_count": task_rollout_display_sub_count,
                    "rollout_display_slowest_count": (
                        task_rollout_display_slowest_count
                    ),
                    "rollout_display_sub_sums": dict(task_rollout_display_sub_sums),
                    "combined_settle_sum": task_combined_settle_sum,
                    "combined_settle_count": task_combined_settle_count,
                    "ranker_call_sum": task_ranker_call_sum,
                    "ranker_call_count": task_ranker_call_count,
                    "retries_sum": task_retry_requests_total,
                    "retries_count": 1 if task_retry_metric_seen else 0,
                    "retry_requests_total": task_retry_requests_total,
                    "retry_time_by_phase": task_retry_time_by_phase,
                    "guest_mem_used_max": task_guest_mem_used_max,
                    "wall_seconds": _task_wall_seconds,
                }
                if _task_is_completed:
                    TRAJ_SUMMARY_CACHE[task_dir] = task_summary
                write_monitor_timing_summary(task_dir, traj_file, task_summary)
    except Exception as e:
        return {"_error": str(e)}

    context = locals()
    return {name: context[name] for name in AGGREGATE_SCAN_CONTEXT_KEYS}
