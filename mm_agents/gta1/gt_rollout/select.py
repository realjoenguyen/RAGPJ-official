"""Candidate selection pipeline: rollout → persist → judge → chain/cleanup."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.gt_rollout.all_candidates import rollout_all_candidates
from mm_agents.gta1.gt_rollout.grounding import pre_ground_candidates
from mm_agents.gta1.gt_rollout.io_utils import save_rollout_screenshot
from mm_agents.gta1.gt_rollout.parallel.shared import PARALLEL_MANAGER_TIMING_KEYS
from mm_agents.gta1.gt_rollout.snapshot import (
    consume_async_reference_state0,
    discard_async_reference_state0,
    ensure_snapshot_ready,
    join_async_last_loadvm,
    normalize_restored_main_state0,
    publish_restored_main_cursor,
    start_async_last_loadvm,
)
from mm_agents.gta1.gt_rollout.state_checks import (
    _capture_current_screenshot,
    assert_loadvm_state0_screenshots_consistent,
    loadvm_state0_assertions_enabled,
)
from mm_agents.gta1.gt_rollout.judge import judge_with_next_gt_states

logger = logging.getLogger("desktopenv.agent")


_CANDIDATE_DISPLAY_KEYS = (
    "policy_s",
    "grounding_s",
    "eval_s",
    "action_exec_s",
    "ui_settle_s",
    "screenshot_s",
    "ss_capture_s",
    "ss_encode_s",
    "ss_net_s",
    "ss_pre_sleep_s",
    "ss_retry_sleep_s",
    "ss_failed_http_s",
    "ss_fallback_s",
    "ss_attempts",
    "loadvm_s",
    "recovery_s",
    "state0_capture_s",
    "state0_wait_s",
    "active_window_s",
    "loading_tracker_s",
    "state_assert_s",
    "post_loadvm_s",
    "vlc_rect_s",
    "parallel_overhead_s",
)

_PARALLEL_OVERHEAD_DETAIL_KEYS = tuple(
    key
    for key in PARALLEL_MANAGER_TIMING_KEYS
    if key.startswith("parallel_")
    and key not in {"parallel_candidate_workers_s", "parallel_barrier_s"}
)

_CANDIDATE_WALL_KEYS = tuple(
    key
    for key in _CANDIDATE_DISPLAY_KEYS
    if key not in {"ss_attempts", "state0_capture_s", "state0_wait_s"}
)

_PER_CANDIDATE_ROLLOUT_KEYS = (
    "policy_s",
    "grounding_s",
    "eval_s",
    "action_exec_s",
    "ui_settle_s",
    "screenshot_s",
    "active_window_s",
    "loading_tracker_s",
    "state_assert_s",
    "post_loadvm_s",
    "vlc_rect_s",
    "loadvm_s",
    "recovery_s",
    "parallel_overhead_s",
)

_VISIBLE_ROLLOUT_PHASE_KEYS = (
    "savevm_s",
    "pre_grounding_s",
    "ref_screenshot_s",
    "policy_s",
    "grounding_s",
    "eval_s",
    "action_exec_s",
    "ui_settle_s",
    "screenshot_s",
    "state0_wait_s",
    "active_window_s",
    "loading_tracker_s",
    "state_assert_s",
    "post_loadvm_s",
    "vlc_rect_s",
    "post_judge_restore_s",
    "loadvm_s",
    "recovery_s",
    *_PARALLEL_OVERHEAD_DETAIL_KEYS,
)


def _float_timing(value) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _state0_wait_value(timing: Dict) -> float:
    """Return critical-path State0 time, with legacy capture fallback."""
    if "state0_wait_s" in timing:
        return _float_timing(timing.get("state0_wait_s"))
    return _float_timing(timing.get("state0_capture_s"))


def _visible_rollout_phase_value(agg: Dict, key: str) -> float:
    if key == "state0_wait_s":
        display_key = "display_state0_wait_s"
        if display_key in agg:
            return _float_timing(agg.get(display_key))
        return _state0_wait_value(agg)
    display_key = f"display_{key}"
    if key in _CANDIDATE_DISPLAY_KEYS and display_key in agg:
        return _float_timing(agg.get(display_key))
    return _float_timing(agg.get(key))


def _visible_rollout_phase_sum(agg: Dict) -> float:
    total_s = sum(
        _visible_rollout_phase_value(agg, key) for key in _VISIBLE_ROLLOUT_PHASE_KEYS
    )
    split_barrier_s = _float_timing(
        agg.get("parallel_worker_barrier_s")
    ) + _float_timing(agg.get("parallel_rollout_barrier_s"))
    if split_barrier_s <= 0.0:
        total_s += _float_timing(agg.get("parallel_barrier_s"))
    return total_s


def _parallel_overhead_detail_sum(agg: Dict) -> float:
    return sum(_float_timing(agg.get(key)) for key in _PARALLEL_OVERHEAD_DETAIL_KEYS)


def _sync_parallel_overhead_total(agg: Dict) -> None:
    agg["parallel_overhead_s"] = max(
        _float_timing(agg.get("parallel_overhead_s")),
        _parallel_overhead_detail_sum(agg),
        _float_timing(agg.get("parallel_barrier_s")),
    )


def _add_manager_timing(agg: Dict, manager_timing: Dict) -> None:
    if not isinstance(manager_timing, dict):
        return
    for key in PARALLEL_MANAGER_TIMING_KEYS:
        value = _float_timing(manager_timing.get(key))
        if value <= 0.0:
            continue
        agg[key] = _float_timing(agg.get(key)) + value
        display_key = f"display_{key}"
        if key in _CANDIDATE_DISPLAY_KEYS and display_key in agg:
            agg[display_key] = _float_timing(agg.get(display_key)) + value


def _add_split_barrier_time(agg: Dict, key: str, residual_s: float) -> None:
    if residual_s <= 0.05:
        return
    agg[key] = _float_timing(agg.get(key)) + residual_s
    # Legacy compatibility: existing monitor summaries and saved analyses know
    # only parallel_barrier_s, so keep it as the total of the split fields.
    agg["parallel_barrier_s"] = (
        _float_timing(agg.get("parallel_barrier_s")) + residual_s
    )


def _attribute_candidate_worker_barrier_time(agg: Dict) -> None:
    worker_wall_s = _float_timing(agg.get("parallel_candidate_workers_s"))
    if worker_wall_s <= 0.0:
        return
    measured_worker_s = sum(
        _visible_rollout_phase_value(agg, key)
        for key in (
            "state0_wait_s",
            "action_exec_s",
            "ui_settle_s",
            "screenshot_s",
            "active_window_s",
            "loading_tracker_s",
            "state_assert_s",
            "post_loadvm_s",
            "vlc_rect_s",
        )
    )
    residual_s = max(0.0, worker_wall_s - measured_worker_s)
    _add_split_barrier_time(agg, "parallel_worker_barrier_s", residual_s)


def _attribute_unreported_candidate_wall_time(agg: Dict) -> None:
    """Expose rollout wall time not covered by explicit subphase timers.

    ``candidates_s`` is the full rollout_all_candidates() wall time, while the
    candidate subfields are narrower inner timers.  For monitor display, keep
    ``candidates_s`` as a diagnostic total and report any otherwise invisible
    residual as ``parallel_overhead_s`` instead of folding it into a named
    phase like grounding.
    """
    total_s = _float_timing(agg.get("total_s"))
    if total_s <= 0:
        return
    visible_s = _visible_rollout_phase_sum(agg)
    residual_s = max(0.0, total_s - visible_s)
    _add_split_barrier_time(agg, "parallel_rollout_barrier_s", residual_s)

    _sync_parallel_overhead_total(agg)


def _candidate_rollout_seconds(candidate_timing: Dict) -> float:
    """Return the measured rollout work for one candidate action."""
    return round(
        sum(
            _float_timing(candidate_timing.get(key))
            for key in _PER_CANDIDATE_ROLLOUT_KEYS
        )
        + _state0_wait_value(candidate_timing),
        6,
    )


def _candidate_wall_seconds(candidate_timing: Dict) -> float:
    return sum(
        _float_timing(candidate_timing.get(key)) for key in _CANDIDATE_WALL_KEYS
    ) + _state0_wait_value(candidate_timing)


def _add_display_candidate_timing(agg: Dict, candidate_timings: List) -> None:
    active = [
        (idx, ct)
        for idx, ct in enumerate(candidate_timings)
        if isinstance(ct, dict) and not ct.get("skipped")
    ]
    if not active:
        agg["display_timing_source"] = "aggregate"
        return

    if len(active) > 1:
        idx, display_ct = max(
            active,
            key=lambda item: _candidate_wall_seconds(item[1]),
        )
        agg["display_timing_source"] = "slowest_candidate"
        agg["display_candidate_idx"] = idx
    else:
        _idx, display_ct = active[0]
        agg["display_timing_source"] = "aggregate"

    for key in _CANDIDATE_DISPLAY_KEYS:
        agg[f"display_{key}"] = _float_timing(display_ct.get(key))


def _save_rollout_trajectory_screenshots(
    agent,
    step_num: int,
    candidate_idx: int,
    traj: List[Tuple[str, Optional[bytes]]],
):
    """Persist all post-action screenshots for one candidate.

    Keeps the legacy single-string shape for depth=1. For deeper rollouts,
    returns a list where index 0 is State 1, index 1 is State 2, and so on.
    """
    paths: List[Optional[str]] = []
    for horizon_idx, (_, screenshot_bytes) in enumerate(traj or []):
        suffix = None if horizon_idx == 0 else f"state{horizon_idx + 1}"
        paths.append(
            save_rollout_screenshot(
                agent,
                step_num,
                candidate_idx,
                screenshot_bytes,
                suffix=suffix,
            )
        )
    if len(paths) == 1:
        return paths[0]
    return paths


def _capture_fresh_screenshot(agent) -> Optional[bytes]:
    """Best-effort fresh screenshot from the VM controller."""
    if agent._controller is not None:
        try:
            return agent._controller.get_screenshot()
        except Exception as e:
            logger.warning("GT-Rollout: failed to re-capture obs screenshot: %s", e)
    return None


def _judge_grounding_eligible_candidates(
    agent,
    instruction: str,
    obs: Dict,
    proposed_actions: List[Dict],
    trajectories: List[List[Tuple[str, Optional[bytes]]]],
    *,
    valid_responses: Optional[List[str]] = None,
    current_step_tokens_ref: Optional[Dict] = None,
    select_tokens_ref: Optional[Dict] = None,
) -> Tuple[int, str]:
    """Judge only candidates whose rollout action grounded successfully."""
    grounding_failed = list(getattr(agent, "_candidate_grounding_failed", None) or [])
    eligible_indices = [
        idx
        for idx in range(len(proposed_actions))
        if idx >= len(grounding_failed) or not grounding_failed[idx]
    ]
    excluded_indices = [
        idx
        for idx in range(len(proposed_actions))
        if idx < len(grounding_failed) and grounding_failed[idx]
    ]

    if not eligible_indices:
        template = valid_responses[0] if valid_responses else ""
        fail_response = agent.policy.make_terminal_response(template, "agent.fail()")
        if valid_responses is not None:
            valid_responses.append(fail_response)
        selected_idx = len(proposed_actions)
        proposed_actions.append({"action": "agent.fail()"})
        return (
            selected_idx,
            f"GT-Rollout: all {selected_idx} candidates failed grounding; "
            "selecting agent.fail()",
        )

    eligible_actions = [proposed_actions[idx] for idx in eligible_indices]
    eligible_trajectories = [
        trajectories[idx] if idx < len(trajectories) else [] for idx in eligible_indices
    ]
    eligible_idx, explaining = judge_with_next_gt_states(
        agent,
        instruction,
        obs,
        eligible_actions,
        eligible_trajectories,
        current_step_tokens_ref=current_step_tokens_ref,
        select_tokens_ref=select_tokens_ref,
    )
    if not isinstance(eligible_idx, int) or not 0 <= eligible_idx < len(
        eligible_indices
    ):
        raise RuntimeError(
            "GT-Rollout: Judge selected invalid eligible candidate index "
            f"{eligible_idx!r} for {len(eligible_indices)} candidates"
        )

    selected_idx = eligible_indices[eligible_idx]
    if excluded_indices:
        logger.info(
            "GT-Rollout: Judge candidate map eligible=%s excluded_grounding=%s "
            "selected_local=%d selected_original=%d",
            eligible_indices,
            excluded_indices,
            eligible_idx,
            selected_idx,
        )
    return selected_idx, explaining


def select_candidate(
    agent,
    instruction: str,
    obs: Dict,
    valid_responses: List[str],
    proposed_actions: List[Dict],
    history_entries: List[Dict],
    *,
    current_step_tokens_ref: Optional[Dict] = None,
    select_tokens_ref: Optional[Dict] = None,
    policy_tokens_ref: Optional[Dict] = None,
    grounding_tokens_ref: Optional[Dict] = None,
    policy_response_done_time: float = 0.0,
) -> Tuple[int, str, float]:
    """GT-Rollout selection: execute each candidate on real VM, screenshot, judge."""
    if not valid_responses or not proposed_actions:
        return (0, "", 0.0)

    if agent._should_skip_rollout():
        raise RuntimeError(
            "GT-Rollout: _should_skip_rollout() returned True — refusing to "
            "silently fall back to default judge. Fix the underlying cause."
        )

    if not agent._snapshot_mgr or not agent._controller:
        raise RuntimeError(
            "GT-Rollout: snapshot manager or controller not set — refusing to "
            "silently fall back to default judge. Fix the underlying cause."
        )

    # Preserve the original screenshot (what the policy LLM actually saw)
    # for monitor display / traj saving.
    if obs and isinstance(obs, dict) and obs.get("screenshot"):
        obs["policy_screenshot_png"] = obs["screenshot"]

    t0 = time.time()

    # Serial path: kick off parallel grounding for all candidates NOW,
    # before waiting for savevm. compute_coordinates is thread-safe (pure vLLM
    # call). The eval step inside pre_ground_candidates is serialized internally.
    # With savevm~7s and parallel grounding~5.5s (zoom_in), grounding finishes
    # before savevm → ~0s net grounding cost.
    # Parallel path handles its own grounding inside rollout_all_candidates.
    _will_use_parallel = agent._parallel_mgr is not None and len(proposed_actions) > 1
    # Lifecycle normalization must follow the path selected for this step, not
    # merely the presence of a manager (single-candidate rollouts stay serial).
    agent._gt_rollout_parallel_active = _will_use_parallel
    _pre_ground_thread: Optional[threading.Thread] = None
    _t_pre_ground_start = time.time()
    if not _will_use_parallel:
        _pre_ground_thread = threading.Thread(
            target=pre_ground_candidates,
            args=(agent, proposed_actions, valid_responses, obs),
            kwargs={
                "current_step_tokens_ref": current_step_tokens_ref,
                "grounding_tokens_ref": grounding_tokens_ref,
            },
            daemon=True,
            name="gt-rollout-pre-ground",
        )
        _pre_ground_thread.start()

    _t_savevm = time.time()
    ensure_snapshot_ready(agent)
    savevm_wait_s = time.time() - _t_savevm
    savevm_s = float(getattr(agent, "_last_savevm_actual_s", savevm_wait_s) or 0.0)
    savevm_mode = getattr(agent, "_last_savevm_mode", "unknown")
    recorded_wait_s = getattr(agent, "_last_savevm_wait_s", None)
    if recorded_wait_s is not None:
        savevm_wait_s = float(recorded_wait_s or 0.0)

    # Join grounding thread (should already be done; savevm >= grounding wall-time).
    pre_grounding_s = 0.0
    if _pre_ground_thread is not None:
        _pre_ground_thread.join()
        pre_grounding_s = time.time() - _t_pre_ground_start
        logger.info(
            "GT-Rollout: pre-grounding completed in %.2fs "
            "(savevm=%.2fs mode=%s wait=%.2fs)",
            pre_grounding_s,
            savevm_s,
            savevm_mode,
            savevm_wait_s,
        )

    # Capture the reference screenshot from the snapshotted state by doing a
    # loadvm round-trip.  savevm freezes the VM at a point in time, but after
    # savevm completes the VM resumes and its screen drifts (menu animations,
    # notification toasts, cursor blinks).  A loadvm restores the exact
    # snapshot state, so the screenshot we capture will be pixel-identical to
    # what every subsequent loadvm produces — eliminating STATE0 MISMATCH.
    #
    # Previously the fresh capture happened BEFORE savevm, leaving a window
    # for UI drift between the capture and the snapshot.  Moving it to after
    # savevm (without loadvm) didn't help either because the VM resumes
    # running after savevm completes.
    _t_refss = time.time()
    assert_loadvm_state0 = loadvm_state0_assertions_enabled()
    skip_state0 = (
        os.environ.get("GT_ROLLOUT_SKIP_STATE0_VERIFY", "1") == "1"
        and not assert_loadvm_state0
    )
    if (
        not skip_state0
        and obs
        and isinstance(obs, dict)
        and obs.get("policy_screenshot_png")
    ):
        fresh = None
        try:
            _, fresh = consume_async_reference_state0(agent)
        except Exception as e:
            logger.warning(
                "GT-Rollout: async reference State0 failed; using sync fallback: %s",
                e,
            )
            discard_async_reference_state0(agent)
        if not fresh:
            try:
                agent._snapshot_mgr.loadvm(agent._snapshot_name)
                fresh = normalize_restored_main_state0(
                    agent,
                    snapshot_mgr=agent._snapshot_mgr,
                )
                if fresh is None:
                    fresh = _capture_fresh_screenshot(agent)
            except Exception as e:
                logger.warning(
                    "GT-Rollout: post-savevm loadvm for reference screenshot "
                    "failed: %s",
                    e,
                )
        if fresh:
            obs["screenshot"] = fresh
    else:
        # Async savevm cannot know whether policy will produce a reference
        # screenshot. Drain an unused prefetch so the main VM is never left
        # paused on a skip/compatibility path.
        discard_async_reference_state0(agent)
    ref_screenshot_s = time.time() - _t_refss

    # Reference-load verification can be disabled, but candidate clones still
    # need the live pointer coordinates to preserve deterministic hover UI.
    publish_restored_main_cursor(agent)

    _t_candidates = time.time()
    trajectories, rollout_state0_screenshots, use_chaining = rollout_all_candidates(
        agent,
        proposed_actions,
        valid_responses=valid_responses,
        obs=obs,
        current_step_tokens_ref=current_step_tokens_ref,
        policy_tokens_ref=policy_tokens_ref,
        grounding_tokens_ref=grounding_tokens_ref,
    )
    assert_loadvm_state0_screenshots_consistent(agent, rollout_state0_screenshots)
    candidates_s = time.time() - _t_candidates
    rollout_time = time.time() - t0
    # Record GT rollout time so predict() can expose it as rollout_call_s,
    # mirroring the R-WoM agent (rollout time tracked separately from judge).
    agent._rollout_call_s = rollout_time

    # Persist rollout screenshots to disk for monitor UI inspection.
    # Save both the post-loadvm/pre-action state ("State 0") and the
    # post-action state ("State 1") for each candidate.
    # current_step is already 1-based (initialized to 1 in GTA1Agent.__init__),
    # so the on-disk dir name should be step_<current_step>, not +1.
    step_num = agent.current_step
    saved_state0_paths: List[Optional[str]] = []
    saved_paths: List[Optional[str]] = []
    for j, traj in enumerate(trajectories):
        state0_bytes = (
            rollout_state0_screenshots[j]
            if j < len(rollout_state0_screenshots)
            else None
        )
        saved_state0_paths.append(
            save_rollout_screenshot(
                agent,
                step_num,
                j,
                state0_bytes,
                suffix="state0",
            )
        )
        saved_paths.append(
            _save_rollout_trajectory_screenshots(agent, step_num, j, traj)
        )
    agent._gt_rollouts_state0_last = saved_state0_paths
    agent._gt_rollouts_last = saved_paths
    # Per-candidate grounding-failed flags (parallel to saved_paths).
    # Parallel rollout path doesn't use ground_candidate, so default to False.
    agent._gt_rollouts_grounding_failed_last = list(
        getattr(agent, "_candidate_grounding_failed", [False] * len(saved_paths))
    )
    # Per-candidate grounded pyautogui code (list per horizon step).
    # Populated by rollout_single_action (serial) or rollout_all_candidates
    # (parallel, raw ACI string). Passed through to traj.jsonl so each
    # candidate's concrete execution can be replayed later.
    agent._gt_rollouts_grounded_last = list(
        getattr(agent, "_gt_grounded_actions_last", [[] for _ in saved_paths])
    )
    agent._gt_rollouts_actions_last = list(
        getattr(agent, "_gt_rollout_actions_last", [[] for _ in saved_paths])
    )
    agent._gt_rollouts_thoughts_last = list(
        getattr(agent, "_gt_rollout_thoughts_last", [[] for _ in saved_paths])
    )
    depth = max((len(t) for t in trajectories), default=1)

    # Aggregate per-candidate sub-timings into step-level totals (sum across
    # all active candidates so the breakdown reflects total rollout cost).
    candidate_timings = getattr(agent, "_rollout_candidate_timings", []) or []
    agg = {}
    for key in (
        "policy_s",
        "grounding_s",
        "eval_s",
        "action_exec_s",
        "ui_settle_s",
        "screenshot_s",
        "ss_capture_s",
        "ss_encode_s",
        "ss_net_s",
        "ss_pre_sleep_s",
        "ss_retry_sleep_s",
        "ss_failed_http_s",
        "ss_fallback_s",
        "ss_attempts",
        "loadvm_s",
        "recovery_s",
        "state0_capture_s",
        "state0_wait_s",
        "active_window_s",
        "loading_tracker_s",
        "state_assert_s",
        "post_loadvm_s",
        "vlc_rect_s",
        "parallel_overhead_s",
        *PARALLEL_MANAGER_TIMING_KEYS,
    ):
        vals = []
        for ct in candidate_timings:
            if not ct or ct.get("skipped"):
                continue
            if key == "state0_wait_s":
                vals.append(_state0_wait_value(ct))
            else:
                vals.append(ct.get(key, 0.0))
        agg[key] = sum(vals)
    agg["savevm_s"] = savevm_s
    agg["savevm_wait_s"] = savevm_wait_s
    agg["savevm_mode"] = savevm_mode
    agg["async_savevm_bg_s"] = getattr(agent, "_async_savevm_bg_elapsed", 0.0)
    agg["async_ref_state0_bg_s"] = getattr(agent, "_async_ref_state0_bg_elapsed", 0.0)
    agg["async_ref_state0_wait_s"] = getattr(agent, "_async_ref_state0_wait_s", 0.0)
    agg["pre_grounding_s"] = pre_grounding_s
    agg["ref_screenshot_s"] = ref_screenshot_s
    agg["candidates_s"] = candidates_s
    agg["total_s"] = rollout_time
    agg["n_candidates"] = len(proposed_actions)
    # Per-candidate settle/exec times so STATE1-mismatch analysis can diff
    # the exact candidate's settle against the live replay (the summed
    # `ui_settle_s` hides per-candidate cap hits). skipped candidates -> None.
    agg["per_candidate_settle_s"] = [
        (ct.get("ui_settle_s", 0.0) if (ct and not ct.get("skipped")) else None)
        for ct in candidate_timings
    ]
    agg["per_candidate_first_settle_s"] = [
        (
            (ct.get("ui_settle_steps_s") or [None])[0]
            if (ct and not ct.get("skipped"))
            else None
        )
        for ct in candidate_timings
    ]
    agg["per_candidate_settle_steps_s"] = [
        (
            list(ct.get("ui_settle_steps_s") or [])
            if (ct and not ct.get("skipped"))
            else None
        )
        for ct in candidate_timings
    ]
    agg["per_candidate_action_exec_s"] = [
        (ct.get("action_exec_s", 0.0) if (ct and not ct.get("skipped")) else None)
        for ct in candidate_timings
    ]
    agg["per_candidate_rollout_s"] = [
        (_candidate_rollout_seconds(ct) if (ct and not ct.get("skipped")) else None)
        for ct in candidate_timings
    ]
    _add_display_candidate_timing(agg, candidate_timings)
    _add_manager_timing(agg, getattr(agent, "_rollout_manager_timings", {}) or {})
    _attribute_candidate_worker_barrier_time(agg)
    _attribute_unreported_candidate_wall_time(agg)
    agent._rollout_sub_timings = agg

    logger.info(
        "GT-Rollout: %d rollouts (depth=%d) completed in %.1fs "
        "[savevm=%.1f(mode=%s wait=%.1f async_bg=%.1f) "
        "pre_ground=%.1f ref_ss=%.1f(bg=%.1f wait=%.1f) candidates=%.1f "
        "(horizon_policy_work_sum=%.1f candidate_grounding_work_sum=%.1f "
        "display_candidate_grounding=%.1f eval=%.1f action=%.1f settle=%.1f "
        "ss=%.1f(cap=%.1f enc=%.1f net=%.1f pre=%.1f retry=%.1f failed_http=%.1f fb=%.1f att=%d) "
        "state0=%.1f(work=%.1f) active_win=%.1f loading=%.1f state_assert=%.1f "
        "post_loadvm=%.1f vlc_rect=%.1f loadvm=%.1f recovery=%.1f "
        "parallel=(qemu_cmd=%.1f pause=%.1f resume=%.1f overlay=%.1f "
        "prewarm=%.1f vmstate_copy=%.1f ports=%.1f launch=%.1f stop=%.1f "
        "cleanup=%.1f finalize=%.1f worker_barrier=%.1f "
        "rollout_barrier=%.1f barrier=%.1f overhead=%.1f))]",
        len(proposed_actions),
        depth,
        rollout_time,
        savevm_s,
        savevm_mode,
        savevm_wait_s,
        agg["async_savevm_bg_s"],
        pre_grounding_s,
        ref_screenshot_s,
        agg["async_ref_state0_bg_s"],
        agg["async_ref_state0_wait_s"],
        candidates_s,
        agg["policy_s"],
        agg["grounding_s"],
        _float_timing(agg.get("display_grounding_s", agg["grounding_s"])),
        agg["eval_s"],
        agg["action_exec_s"],
        agg["ui_settle_s"],
        agg["screenshot_s"],
        agg["ss_capture_s"],
        agg["ss_encode_s"],
        agg["ss_net_s"],
        agg["ss_pre_sleep_s"],
        agg["ss_retry_sleep_s"],
        agg["ss_failed_http_s"],
        agg["ss_fallback_s"],
        int(agg["ss_attempts"]),
        agg["state0_wait_s"],
        agg["state0_capture_s"],
        agg["active_window_s"],
        agg["loading_tracker_s"],
        agg["state_assert_s"],
        agg["post_loadvm_s"],
        agg["vlc_rect_s"],
        agg["loadvm_s"],
        agg["recovery_s"],
        agg["parallel_qemu_cmd_s"],
        agg["parallel_pause_main_s"],
        agg["parallel_resume_main_s"],
        agg["parallel_overlay_s"],
        agg["parallel_prewarm_s"],
        agg["parallel_vmstate_copy_s"],
        agg["parallel_port_alloc_s"],
        agg["parallel_vm_launch_s"],
        agg["parallel_vm_stop_s"],
        agg["parallel_cleanup_s"],
        agg["parallel_finalize_s"],
        agg["parallel_worker_barrier_s"],
        agg["parallel_rollout_barrier_s"],
        agg["parallel_barrier_s"],
        agg["parallel_overhead_s"],
    )

    warm_pool_on = bool(
        agent._parallel_mgr and getattr(agent._parallel_mgr, "warm_pool_enabled", False)
    )
    restore_during_judge = warm_pool_on and _will_use_parallel
    if restore_during_judge:
        # Warm candidates run on separate VMs, so the main VM keeps advancing
        # while rollout executes. Load State 0 concurrently with the Judge,
        # then hold the restored guest paused until the Judge returns so
        # time-sensitive dialogs cannot expire. Cold chaining is excluded
        # because its current State 0 can live only in a retained candidate
        # overlay while the main snapshot name is stale.
        logger.info("GT-Rollout: restoring main VM during warm rollout judge")
        start_async_last_loadvm(agent, pause_after_restore=True)

    judge_t0 = time.time()
    try:
        selected_idx, explaining = _judge_grounding_eligible_candidates(
            agent,
            instruction,
            obs,
            proposed_actions,
            trajectories,
            valid_responses=valid_responses,
            current_step_tokens_ref=current_step_tokens_ref,
            select_tokens_ref=select_tokens_ref,
        )
    except BaseException:
        # Direct callers do not necessarily pass through predict()'s unwind
        # handler. Drain the restore here so a paused main VM is always resumed;
        # preserve the Judge exception if restore cleanup also fails.
        try:
            join_async_last_loadvm(agent)
        except BaseException as restore_error:  # noqa: BLE001
            logger.warning(
                "GT-Rollout: async main restore cleanup failed after Judge error: %s",
                restore_error,
            )
        raise
    judge_only_s = time.time() - judge_t0

    # Store only the winning rollout's first post-action screenshot so
    # predict() can verify the next-step observation against State 1. Deeper
    # horizon screenshots are judge context, not live-vs-rollout assertions.
    chosen_traj = trajectories[selected_idx] if selected_idx < len(trajectories) else []
    agent._expected_next_screenshot = chosen_traj[0][1] if chosen_traj else None
    agent._expected_next_screenshot_idx = selected_idx
    agent._expected_next_vlc_rect = (
        getattr(agent, "_gt_rollout_vlc_rects_last", {}) or {}
    ).get(selected_idx)

    # Stash the winning candidate's horizon-0 grounded pyautogui code so the
    # commit-dispatch path can reuse it verbatim instead of re-calling the
    # grounding model. Re-grounding produces different coords at temperature=0
    # due to vLLM batching non-determinism (different logit accumulation order
    # flips argmax on close coordinate tokens), causing STATE1 MISMATCH at the
    # next step. The rollout already executed this exact pg_code on the VM
    # successfully, so reusing it eliminates drift by construction.
    grounded_per_cand = getattr(agent, "_gt_grounded_actions_last", None) or []
    agent._selected_candidate_pyautogui = None
    if 0 <= selected_idx < len(grounded_per_cand):
        winner_codes = grounded_per_cand[selected_idx] or []
        if winner_codes:
            first = winner_codes[0]
            if (
                isinstance(first, str)
                and first.strip()
                and first.strip() not in ("WAIT", "FAIL", "DONE")
                and not first.startswith("CALL_HUMAN:")
                and "pyautogui" in first
            ):
                agent._selected_candidate_pyautogui = first
    # Join the last-loadvm restore. Serial rollout can start it from
    # single_action.py; warm parallel starts it above and holds the restored
    # main VM paused during judging. join_async_last_loadvm resumes and recovers
    # it before the State 0 check and commit-dispatch.
    wait_s = join_async_last_loadvm(agent)
    bg_s = getattr(agent, "_async_last_loadvm_bg_elapsed", 0.0)
    agg["async_last_loadvm_bg_s"] = bg_s
    agg["async_last_loadvm_wait_s"] = wait_s
    if bg_s > 0:
        logger.info(
            "GT-Rollout: async last-loadvm completed (bg=%.2fs, main thread waited=%.2fs)",
            bg_s,
            wait_s,
        )
    reported_rollout_time = rollout_time
    if restore_during_judge:
        # The full background restore overlaps judge_only_s. Charge only the
        # residual join + resume/recovery time to rollout wall time; adding
        # bg_s would double-count the overlapped interval.
        agg["post_judge_restore_s"] = wait_s
        reported_rollout_time += wait_s
        agg["total_s"] = reported_rollout_time
        agent._rollout_call_s = reported_rollout_time
        judge_call_s = judge_only_s
    else:
        judge_call_s = time.time() - judge_t0
    if assert_loadvm_state0:
        final_state0 = _capture_current_screenshot(agent)
        if final_state0 is None:
            logger.warning(
                "GT-Rollout: loadvm State0 assertion enabled but final live "
                "State0 screenshot was unavailable"
            )
        else:
            assert_loadvm_state0_screenshots_consistent(
                agent,
                rollout_state0_screenshots,
                live_screenshot=final_state0,
                check_candidates=False,
            )
    agent._gt_judge_call_s = judge_call_s

    # When warm pool is enabled, the finally-block of rollout() already
    # transferred VM ownership to the warm pool. chain_from_best/cleanup_step
    # would kill those VMs — skip both; warm pool owns cross-step reuse.
    if warm_pool_on:
        pass
    elif use_chaining and agent._parallel_mgr:
        agent._parallel_mgr.chain_from_best(selected_idx)
    elif agent._parallel_mgr:
        agent._parallel_mgr.cleanup_step()

    # Base agent stores the third return value as judge_call_s in step_data.
    # We return the total (rollout + judge LLM); predict() then splits them
    # apart so the monitor can show GT rollout and judge times separately.
    return (selected_idx, explaining, reported_rollout_time + judge_call_s)
