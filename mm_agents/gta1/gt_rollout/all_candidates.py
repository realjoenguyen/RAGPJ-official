"""Rollout orchestration for all proposed candidate actions."""

from __future__ import annotations

import logging
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.gt_rollout.grounding import (
    _assign_aci_coordinates,
    _create_grounding_request_fn,
    _eval_grounded_action,
    _is_terminal_or_passthrough,
    _needs_grounding,
    _parallel_dispatch_action,
    prepare_parallel_grounded_actions,
)
from mm_agents.gta1.gt_rollout.horizon import (
    policy_single_action as _horizon_policy_single_action,
)
from mm_agents.gta1.gt_rollout.records import (
    _store_candidate_timing,
    _store_rollout_actions,
    _store_rollout_thoughts,
)
from mm_agents.gta1.gt_rollout.single_action import (
    _prepare_horizon_action_for_eval,
    rollout_single_action,
)
from mm_agents.gta1.gt_rollout.state_checks import _assert_state0_matches_obs
from mm_agents.gta1.gt_rollout.parallel.shared import make_parallel_manager_timing

logger = logging.getLogger("desktopenv.agent")


def _sync_parallel_manager_timing(agent) -> None:
    timing = getattr(
        getattr(agent, "_parallel_mgr", None), "_last_rollout_manager_timing", None
    )
    if isinstance(timing, dict):
        agent._rollout_manager_timings = dict(timing)


def _record_horizon_capture_failure(agent, idx: int, reason: str) -> None:
    """Record a horizon capture failure without silently deactivating reuse."""
    failures = getattr(agent, "_candidate_horizon_failed", None)
    required = max(
        idx + 1,
        len(getattr(agent, "_gt_rollout_actions_last", []) or []),
    )
    if not isinstance(failures, list):
        failures = [False] * required
    elif len(failures) < required:
        failures.extend([False] * (required - len(failures)))
    failures[idx] = True
    agent._candidate_horizon_failed = failures
    logger.error(
        "GT-Rollout: candidate %d horizon capture failure: %s",
        idx,
        reason,
    )


def _horizon_capture_failed(agent) -> bool:
    return any(
        bool(failed)
        for failed in (getattr(agent, "_candidate_horizon_failed", []) or [])
    )


def _invalidate_horizon_pool(agent, reason: str) -> None:
    """Destroy all candidate ownership before horizon results can be retained."""
    manager = getattr(agent, "_parallel_mgr", None)
    if manager is None:
        return
    already_invalidated = getattr(agent, "_horizon_pool_invalidated", False)
    pool = getattr(manager, "_warm_pool", None)
    has_local_ownership = any(
        bool(getattr(manager, attr, None))
        for attr in ("_rollout_pids", "_port_pairs", "_overlay_disks")
    )
    if already_invalidated and pool is None and not has_local_ownership:
        return
    agent._horizon_pool_invalidated = True
    manager._warm_pool_invalidated = True
    invalidate = getattr(manager, "invalidate_warm_pool", None)
    if callable(invalidate):
        invalidate(reason)
    else:
        cleanup = getattr(manager, "cleanup_all", None)
        if callable(cleanup):
            cleanup()
        elif pool is not None or has_local_ownership:
            raise RuntimeError(
                "GT-Rollout: horizon capture failed but candidate cleanup "
                "is unavailable"
            )
        else:
            # Unit-test shims may represent no actual VM ownership. Real
            # managers always expose cleanup_all/invalidate_warm_pool.
            logger.critical(
                "GT-Rollout: horizon capture failed without candidate "
                "ownership or cleanup API; pool retention disabled"
            )
    if getattr(manager, "_warm_pool", None) is not None or any(
        bool(getattr(manager, attr, None))
        for attr in ("_rollout_pids", "_port_pairs", "_overlay_disks")
    ):
        raise RuntimeError(
            "GT-Rollout: horizon capture failed but candidate ownership remains "
            "after cleanup"
        )


def _valid_horizon_capture(capture) -> bool:
    return (
        isinstance(capture, (list, tuple))
        and len(capture) >= 3
        and capture[0] is not None
        and capture[1] is not None
    )


def _sync_horizon_execution_failures(agent) -> None:
    """Copy manager-side follow-up failures into agent retention state."""
    manager = getattr(agent, "_parallel_mgr", None)
    failures = getattr(manager, "_horizon_capture_failures", None)
    if not isinstance(failures, (list, tuple)):
        return
    for idx, failed in enumerate(failures):
        if failed:
            _record_horizon_capture_failure(
                agent, idx, "parallel manager execution failure ledger"
            )


def _merge_parallel_candidate_execution_failures(
    agent, n_candidates: int
) -> List[bool]:
    """Make cold repair/execute failures ineligible for Judge/chaining."""
    repair_failures = getattr(agent._parallel_mgr, "_candidate_repair_failed", None)
    execution_failures = getattr(
        agent._parallel_mgr, "_candidate_execution_failed", None
    )
    horizon_failures = getattr(agent, "_candidate_horizon_failed", None)
    failures = [
        (
            bool(repair_failures[idx])
            if isinstance(repair_failures, (list, tuple)) and idx < len(repair_failures)
            else False
        )
        or (
            bool(execution_failures[idx])
            if isinstance(execution_failures, (list, tuple))
            and idx < len(execution_failures)
            else False
        )
        or (
            bool(horizon_failures[idx])
            if isinstance(horizon_failures, (list, tuple))
            and idx < len(horizon_failures)
            else False
        )
        for idx in range(n_candidates)
    ]
    grounding_failures = getattr(agent, "_candidate_grounding_failed", None)
    if (
        not isinstance(grounding_failures, list)
        or len(grounding_failures) != n_candidates
    ):
        grounding_failures = [False] * n_candidates
        agent._candidate_grounding_failed = grounding_failures
    for idx, failed in enumerate(failures):
        if failed:
            grounding_failures[idx] = True
    return failures


def _merge_candidate_timing(agent, idx: int, timing: Optional[Dict]) -> None:
    if timing is None:
        return
    existing = None
    timings = getattr(agent, "_rollout_candidate_timings", None)
    if isinstance(timings, list) and idx < len(timings):
        existing = timings[idx]
    if not isinstance(existing, dict):
        _store_candidate_timing(agent, idx, timing)
        return

    merged = dict(existing)
    for key, value in timing.items():
        if isinstance(value, bool):
            merged[key] = bool(merged.get(key)) and value
        elif isinstance(value, (int, float)):
            merged[key] = float(merged.get(key, 0.0) or 0.0) + value
        elif isinstance(value, list):
            prior = merged.get(key)
            merged[key] = (list(prior) if isinstance(prior, list) else []) + list(value)
        elif value and not merged.get(key):
            merged[key] = value
    _store_candidate_timing(agent, idx, merged)


def _eval_parallel_horizon_action(
    agent,
    action_code: str,
    latest_screenshot: bytes,
    action_idx: int,
    current_step_tokens_ref: Optional[Dict],
    grounding_tokens_ref: Optional[Dict] = None,
) -> Optional[str]:
    needs_grounding = _needs_grounding(action_code)
    t_ground = time.time()
    grounding_ok = _prepare_horizon_action_for_eval(
        agent,
        action_code,
        latest_screenshot,
        action_idx,
        current_step_tokens_ref=current_step_tokens_ref,
        grounding_tokens_ref=grounding_tokens_ref,
    )
    grounding_s = time.time() - t_ground if needs_grounding else 0.0
    if grounding_s:
        _merge_candidate_timing(
            agent,
            action_idx,
            {"grounding_s": grounding_s, "skipped": False},
        )
    if not grounding_ok:
        logger.warning(
            "GT-Rollout: parallel candidate %d horizon action grounding failed; "
            "stopping trajectory",
            action_idx,
        )
        agent._candidate_grounding_failed[action_idx] = True
        return None
    t_eval = time.time()
    try:
        evaluated = _eval_grounded_action(agent, action_code)
    except Exception as exc:
        _merge_candidate_timing(
            agent,
            action_idx,
            {"eval_s": time.time() - t_eval, "skipped": False},
        )
        logger.warning(
            "GT-Rollout: parallel eval of horizon action failed for candidate %d: "
            "%s (%s)",
            action_idx,
            action_code[:100],
            exc,
        )
        return None
    _merge_candidate_timing(
        agent,
        action_idx,
        {"eval_s": time.time() - t_eval, "skipped": False},
    )
    if not isinstance(evaluated, str):
        logger.warning(
            "GT-Rollout: parallel horizon action for candidate %d returned non-str: %r",
            action_idx,
            evaluated,
        )
        return None
    return evaluated


def _compute_horizon_grounding_for_eval(
    agent,
    action_code: str,
    latest_screenshot: Optional[bytes],
    action_idx: int,
    current_step_tokens_ref: Optional[Dict],
    grounding_tokens_ref: Optional[Dict] = None,
) -> Tuple[Optional[bool], Optional[Tuple], float]:
    """Compute horizon coordinates without mutating shared ACI state."""
    if not _needs_grounding(action_code):
        return True, (None, None), 0.0
    if latest_screenshot is None:
        logger.warning(
            "GT-Rollout: candidate %d horizon action needs grounding but has no screenshot: %s",
            action_idx,
            action_code[:100],
        )
        return False, None, 0.0
    aci = getattr(agent, "agent", None)
    compute_coordinates = getattr(aci, "compute_coordinates", None)
    if not callable(compute_coordinates):
        return None, None, 0.0

    request_vllm = _create_grounding_request_fn(
        agent,
        current_step_tokens_ref=current_step_tokens_ref,
        grounding_tokens_ref=grounding_tokens_ref,
    )
    started = time.time()
    try:
        coords = compute_coordinates(
            action_code,
            {"screenshot": latest_screenshot},
            request_vllm,
        )
        return True, coords, time.time() - started
    except Exception as exc:
        elapsed = time.time() - started
        logger.warning(
            "GT-Rollout: parallel candidate %d horizon action grounding failed: %s",
            action_idx,
            exc,
        )
        return False, None, elapsed


def _eval_horizon_action_with_coordinates(
    agent,
    action_code: str,
    action_idx: int,
    coords: Optional[Tuple],
) -> Optional[str]:
    # Keep coordinate setup outside the eval-exception handler. Assignment
    # failures must propagate to the pipelined worker for pool invalidation.
    _assign_aci_coordinates(agent, coords or (None, None))
    t_eval = time.time()
    try:
        evaluated = _eval_grounded_action(agent, action_code)
    except Exception as exc:
        _merge_candidate_timing(
            agent,
            action_idx,
            {"eval_s": time.time() - t_eval, "skipped": False},
        )
        logger.warning(
            "GT-Rollout: parallel eval of horizon action failed for candidate %d: "
            "%s (%s)",
            action_idx,
            action_code[:100],
            exc,
        )
        return None
    _merge_candidate_timing(
        agent,
        action_idx,
        {"eval_s": time.time() - t_eval, "skipped": False},
    )
    if not isinstance(evaluated, str):
        logger.warning(
            "GT-Rollout: parallel horizon action for candidate %d returned non-str: %r",
            action_idx,
            evaluated,
        )
        return None
    return evaluated


def _append_parallel_horizon_capture(
    agent,
    trajectories: List[List[Tuple[str, Optional[bytes]]]],
    rollout_actions: List[List[str]],
    rollout_screenshots: List[List[bytes]],
    active: List[bool],
    idx: int,
    action: str,
    capture,
) -> None:
    """Append a follow-up capture and apply the shared failure/stop rules."""
    if not _valid_horizon_capture(capture):
        _record_horizon_capture_failure(
            agent,
            idx,
            "missing state0/post or short capture result",
        )
    post_screenshot = (
        capture[1]
        if isinstance(capture, (list, tuple)) and len(capture) >= 2
        else None
    )
    if isinstance(capture, (list, tuple)) and len(capture) > 2:
        _merge_candidate_timing(agent, idx, capture[2])
    trajectories[idx].append((action, post_screenshot))
    rollout_actions[idx].append(action)
    _store_rollout_actions(agent, idx, rollout_actions[idx])
    if post_screenshot is not None:
        rollout_screenshots[idx].append(post_screenshot)
    else:
        active[idx] = False
    if _is_terminal_or_passthrough(action):
        active[idx] = False


def _extend_parallel_horizon_batched(
    agent,
    trajectories: List[List[Tuple[str, Optional[bytes]]]],
    *,
    depth: int,
    initial_screenshot: Optional[bytes],
    current_step_tokens_ref: Optional[Dict],
    policy_tokens_ref: Optional[Dict],
    grounding_tokens_ref: Optional[Dict],
    rollout_actions: List[List[str]],
    rollout_thoughts: List[List[str]],
    rollout_screenshots: List[List[bytes]],
    active: List[bool],
) -> None:
    """Extend candidates one horizon at a time through the batch API."""
    n_candidates = len(trajectories)
    for horizon_idx in range(1, depth):
        raw_actions: List[Optional[str]] = [None] * n_candidates
        dispatch_actions: List[Dict] = [{"action": "WAIT"} for _ in range(n_candidates)]

        for idx in range(n_candidates):
            if not active[idx]:
                continue
            latest_screenshot = trajectories[idx][-1][1] if trajectories[idx] else None
            if latest_screenshot is None:
                active[idx] = False
                continue
            t_policy = time.time()
            result = _horizon_policy_single_action(
                agent,
                latest_screenshot=latest_screenshot,
                initial_screenshot=initial_screenshot,
                rollout_actions=rollout_actions[idx],
                rollout_thoughts=rollout_thoughts[idx],
                rollout_screenshots=rollout_screenshots[idx],
                horizon_index=horizon_idx,
                candidate_idx=idx,
                current_step_tokens_ref=current_step_tokens_ref,
                policy_tokens_ref=policy_tokens_ref,
            )
            _merge_candidate_timing(
                agent,
                idx,
                {"policy_s": time.time() - t_policy, "skipped": False},
            )
            if not result:
                active[idx] = False
                continue
            next_action, next_thought = result
            raw_actions[idx] = next_action
            rollout_thoughts[idx].append(next_thought)
            _store_rollout_thoughts(agent, idx, rollout_thoughts[idx])

            evaluated = _eval_parallel_horizon_action(
                agent,
                next_action,
                latest_screenshot,
                idx,
                current_step_tokens_ref,
                grounding_tokens_ref=grounding_tokens_ref,
            )
            if evaluated is None:
                trajectories[idx].append((next_action, None))
                rollout_actions[idx].append(next_action)
                _store_rollout_actions(agent, idx, rollout_actions[idx])
                active[idx] = False
                continue
            dispatch_actions[idx] = _parallel_dispatch_action(evaluated, next_action)
            try:
                agent._gt_grounded_actions_last[idx].append(evaluated)
            except (AttributeError, IndexError):
                pass

        if not any(action is not None for action in raw_actions):
            break

        execute_live = getattr(agent._parallel_mgr, "execute_live_actions", None)
        if execute_live is None:
            logger.warning(
                "GT-Rollout: parallel manager has no live action executor; "
                "stopping horizon extension"
            )
            for idx, raw_action in enumerate(raw_actions):
                if raw_action is not None:
                    _record_horizon_capture_failure(
                        agent, idx, "missing horizon action executor"
                    )
            _invalidate_horizon_pool(agent, "missing horizon action executor")
            break
        try:
            captures = execute_live(dispatch_actions)
        except BaseException as exc:
            for idx, raw_action in enumerate(raw_actions):
                if raw_action is not None:
                    _record_horizon_capture_failure(
                        agent, idx, f"horizon action execution exception: {exc}"
                    )
            _invalidate_horizon_pool(agent, "horizon action execution failure")
            if not isinstance(exc, Exception):
                raise
            break
        _sync_horizon_execution_failures(agent)

        for idx, raw_action in enumerate(raw_actions):
            if raw_action is None:
                continue
            capture = (
                captures[idx]
                if isinstance(captures, (list, tuple)) and idx < len(captures)
                else None
            )
            _append_parallel_horizon_capture(
                agent,
                trajectories,
                rollout_actions,
                rollout_screenshots,
                active,
                idx,
                raw_action,
                capture,
            )

        if _horizon_capture_failed(agent):
            _invalidate_horizon_pool(agent, "horizon capture failure")
            break
        if not any(active):
            break


def _extend_parallel_horizon(
    agent,
    trajectories: List[List[Tuple[str, Optional[bytes]]]],
    *,
    depth: int,
    initial_screenshot: Optional[bytes],
    current_step_tokens_ref: Optional[Dict],
    policy_tokens_ref: Optional[Dict] = None,
    grounding_tokens_ref: Optional[Dict] = None,
) -> None:
    n_candidates = len(trajectories)
    if getattr(agent, "_horizon_pool_invalidated", False):
        return
    rollout_actions = [
        list(agent._gt_rollout_actions_last[i])
        if i < len(agent._gt_rollout_actions_last)
        else []
        for i in range(n_candidates)
    ]
    rollout_thoughts = [
        list(agent._gt_rollout_thoughts_last[i])
        if i < len(agent._gt_rollout_thoughts_last)
        else []
        for i in range(n_candidates)
    ]
    rollout_screenshots: List[List[bytes]] = []
    active: List[bool] = []
    for traj in trajectories:
        screenshots = [shot for _action, shot in traj if shot is not None]
        rollout_screenshots.append(screenshots)
        first_action = traj[0][0] if traj else ""
        active.append(
            bool(screenshots) and not _is_terminal_or_passthrough(first_action)
        )

    execute_one = getattr(agent._parallel_mgr, "execute_live_action", None)
    if callable(execute_one):
        prepare_state0 = getattr(agent._parallel_mgr, "prepare_live_state0", None)
        eval_lock = threading.Lock()
        # Serialize each candidate's cancellation check with its guest/QGA
        # dispatch call. A worker that owns this lock is treated as in-flight;
        # waiting workers re-check cancellation before they can dispatch after
        # the deadline.
        dispatch_locks = [threading.Lock() for _ in range(n_candidates)]
        dispatch_state_lock = threading.Lock()
        dispatch_state = {"cancelled": False}
        cancelled_dispatch = object()
        cancel_event = threading.Event()
        workers_done = threading.Event()
        try:
            agent._gt_rollout_cancel_event = cancel_event
            agent._gt_rollout_workers_done = workers_done
        except (AttributeError, TypeError):
            pass

        def _cancelled(idx: int) -> bool:
            if cancel_event.is_set():
                active[idx] = False
                return True
            return False

        class _InFlight:
            """Track outer candidate and background State0 futures together."""

            def __init__(self):
                self.count = 0
                self.lock = threading.Lock()
                self.closed = False

            def add(self) -> None:
                with self.lock:
                    self.count += 1

            def complete(self) -> None:
                with self.lock:
                    self.count -= 1
                    if self.closed and self.count == 0:
                        workers_done.set()

            def track(self, future) -> None:
                future.add_done_callback(lambda _future: self.complete())

            def close(self) -> None:
                with self.lock:
                    self.closed = True
                    if self.count == 0:
                        workers_done.set()

        in_flight = _InFlight()

        def _dispatch(idx: int, call):
            """Linearize cancellation with admission to guest I/O."""
            with dispatch_locks[idx]:
                with dispatch_state_lock:
                    if dispatch_state["cancelled"]:
                        return cancelled_dispatch
                return call()

        def _run_candidate(idx: int, state0_executor: ThreadPoolExecutor) -> None:
            if not active[idx] or _cancelled(idx):
                return
            for horizon_idx in range(1, depth):
                if _cancelled(idx):
                    return
                latest_screenshot = (
                    trajectories[idx][-1][1] if trajectories[idx] else None
                )
                if latest_screenshot is None:
                    active[idx] = False
                    return
                state0_future = None
                if callable(prepare_state0):
                    in_flight.add()
                    try:
                        state0_future = state0_executor.submit(
                            _dispatch,
                            idx,
                            lambda: prepare_state0(idx, latest_screenshot),
                        )
                    except BaseException:
                        in_flight.complete()
                        raise
                    in_flight.track(state0_future)
                if _cancelled(idx):
                    if state0_future is not None:
                        state0_future.cancel()
                    return
                t_policy = time.time()
                result = _horizon_policy_single_action(
                    agent,
                    latest_screenshot=latest_screenshot,
                    initial_screenshot=initial_screenshot,
                    rollout_actions=rollout_actions[idx],
                    rollout_thoughts=rollout_thoughts[idx],
                    rollout_screenshots=rollout_screenshots[idx],
                    horizon_index=horizon_idx,
                    candidate_idx=idx,
                    current_step_tokens_ref=current_step_tokens_ref,
                    policy_tokens_ref=policy_tokens_ref,
                )
                if _cancelled(idx):
                    if state0_future is not None:
                        state0_future.cancel()
                    return
                _merge_candidate_timing(
                    agent,
                    idx,
                    {"policy_s": time.time() - t_policy, "skipped": False},
                )
                if not result:
                    if state0_future is not None:
                        state0_future.cancel()
                    active[idx] = False
                    return
                next_action, next_thought = result
                if _cancelled(idx):
                    if state0_future is not None:
                        state0_future.cancel()
                    return
                rollout_thoughts[idx].append(next_thought)
                _store_rollout_thoughts(agent, idx, rollout_thoughts[idx])

                grounding_ok, coords, grounding_s = _compute_horizon_grounding_for_eval(
                    agent,
                    next_action,
                    latest_screenshot,
                    idx,
                    current_step_tokens_ref,
                    grounding_tokens_ref,
                )
                if _cancelled(idx):
                    if state0_future is not None:
                        state0_future.cancel()
                    return
                if grounding_s:
                    _merge_candidate_timing(
                        agent,
                        idx,
                        {"grounding_s": grounding_s, "skipped": False},
                    )
                # Only eval mutates shared agent.agent coordinate fields. The
                # vLLM grounding request above is intentionally outside the lock.
                with eval_lock:
                    if _cancelled(idx):
                        if state0_future is not None:
                            state0_future.cancel()
                        return
                    if grounding_ok is None:
                        evaluated = _eval_parallel_horizon_action(
                            agent,
                            next_action,
                            latest_screenshot,
                            idx,
                            current_step_tokens_ref,
                            grounding_tokens_ref=grounding_tokens_ref,
                        )
                    elif grounding_ok:
                        evaluated = _eval_horizon_action_with_coordinates(
                            agent,
                            next_action,
                            idx,
                            coords,
                        )
                    else:
                        evaluated = None
                if _cancelled(idx):
                    if state0_future is not None:
                        state0_future.cancel()
                    return
                if evaluated is None:
                    if state0_future is not None:
                        state0_future.cancel()
                    trajectories[idx].append((next_action, None))
                    rollout_actions[idx].append(next_action)
                    _store_rollout_actions(agent, idx, rollout_actions[idx])
                    active[idx] = False
                    return
                try:
                    agent._gt_grounded_actions_last[idx].append(evaluated)
                except (AttributeError, IndexError):
                    pass

                if state0_future is not None:
                    prepared_for_execute = None
                    try:
                        t_state0_wait = time.time()
                        prepared_state0 = state0_future.result()
                        if prepared_state0 is cancelled_dispatch:
                            return
                        state0_wait_s = time.time() - t_state0_wait
                        if not (
                            isinstance(prepared_state0, tuple)
                            and len(prepared_state0) == 2
                        ):
                            raise RuntimeError(
                                "prepare_live_state0 must return (screenshot, timing)"
                            )
                        prepared_screenshot, prepared_timing = prepared_state0
                        prepared_timing = (
                            dict(prepared_timing)
                            if isinstance(prepared_timing, dict)
                            else {}
                        )
                        prepared_timing["state0_wait_s"] = (
                            float(prepared_timing.get("state0_wait_s", 0.0) or 0.0)
                            + state0_wait_s
                        )
                        prepared_for_execute = (
                            prepared_screenshot,
                            prepared_timing,
                        )
                    except Exception as exc:
                        if _cancelled(idx):
                            return
                        _record_horizon_capture_failure(
                            agent,
                            idx,
                            f"background State0 exception: {exc}",
                        )
                        logger.warning(
                            "GT-Rollout: candidate %d background State0 failed; "
                            "capturing synchronously: %s",
                            idx,
                            exc,
                        )
                    if _cancelled(idx):
                        if state0_future is not None:
                            state0_future.cancel()
                        return
                    try:
                        dispatch_action = _parallel_dispatch_action(
                            evaluated, next_action
                        )
                        if prepared_for_execute is not None:
                            capture = _dispatch(
                                idx,
                                lambda: execute_one(
                                    idx,
                                    dispatch_action,
                                    prepared_state0=prepared_for_execute,
                                ),
                            )
                        else:
                            capture = _dispatch(
                                idx, lambda: execute_one(idx, dispatch_action)
                            )
                        if capture is cancelled_dispatch:
                            state0_future.cancel()
                            return
                    except BaseException as exc:
                        if _cancelled(idx):
                            return
                        _record_horizon_capture_failure(
                            agent, idx, f"action/capture exception: {exc}"
                        )
                        active[idx] = False
                        return
                else:
                    if _cancelled(idx):
                        return
                    try:
                        dispatch_action = _parallel_dispatch_action(
                            evaluated, next_action
                        )
                        capture = _dispatch(
                            idx, lambda: execute_one(idx, dispatch_action)
                        )
                        if capture is cancelled_dispatch:
                            return
                    except BaseException as exc:
                        if _cancelled(idx):
                            return
                        _record_horizon_capture_failure(
                            agent, idx, f"action/capture exception: {exc}"
                        )
                        active[idx] = False
                        return
                if _cancelled(idx):
                    return
                if not _valid_horizon_capture(capture):
                    _record_horizon_capture_failure(
                        agent,
                        idx,
                        "missing state0/post or short capture result",
                    )
                post_screenshot = (
                    capture[1]
                    if isinstance(capture, (list, tuple)) and len(capture) >= 2
                    else None
                )
                if isinstance(capture, (list, tuple)) and len(capture) > 2:
                    _merge_candidate_timing(agent, idx, capture[2])
                trajectories[idx].append((next_action, post_screenshot))
                rollout_actions[idx].append(next_action)
                _store_rollout_actions(agent, idx, rollout_actions[idx])
                if post_screenshot is not None:
                    rollout_screenshots[idx].append(post_screenshot)
                else:
                    active[idx] = False
                    return
                if _is_terminal_or_passthrough(next_action):
                    active[idx] = False
                    return

        active_indices = [idx for idx, is_active in enumerate(active) if is_active]
        if not active_indices:
            workers_done.set()
            return
        # Candidate workers are occupied by policy/grounding. State0 needs a
        # distinct executor or submitting it to the same saturated pool would
        # deadlock. Each capture still targets only its candidate VM/QMP port.
        # Do not use executor context managers here. Their implicit
        # shutdown(wait=True) can trap the owner thread after its GT wall
        # deadline when a candidate is stuck in an uninterruptible call.
        state0_executor = ThreadPoolExecutor(
            max_workers=len(active_indices),
            thread_name_prefix="gt-state0",
        )
        executor = ThreadPoolExecutor(
            max_workers=len(active_indices),
            thread_name_prefix="gt-horizon",
        )
        futures = {}

        try:
            for idx in active_indices:
                in_flight.add()
                try:
                    future = executor.submit(_run_candidate, idx, state0_executor)
                except BaseException:
                    in_flight.complete()
                    raise
                in_flight.track(future)
                futures[future] = idx
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    future.result()
                except BaseException as exc:
                    active[idx] = False
                    if not cancel_event.is_set():
                        _record_horizon_capture_failure(
                            agent, idx, f"pipelined horizon exception: {exc}"
                        )
                        logger.error(
                            "GT-Rollout: parallel candidate %d pipelined horizon failed: %s",
                            idx,
                            exc,
                        )
        finally:
            with dispatch_state_lock:
                dispatch_state["cancelled"] = True
            cancel_event.set()
            in_flight.close()
            for future in futures:
                future.cancel()
            # Candidate/state0 workers may still be running after the owner
            # deadline. Cancellation is best effort; never wait for them here.
            executor.shutdown(wait=False, cancel_futures=True)
            state0_executor.shutdown(wait=False, cancel_futures=True)
        if _horizon_capture_failed(agent):
            _invalidate_horizon_pool(agent, "parallel horizon capture failure")
        return

    _extend_parallel_horizon_batched(
        agent,
        trajectories,
        depth=depth,
        initial_screenshot=initial_screenshot,
        current_step_tokens_ref=current_step_tokens_ref,
        policy_tokens_ref=policy_tokens_ref,
        grounding_tokens_ref=grounding_tokens_ref,
        rollout_actions=rollout_actions,
        rollout_thoughts=rollout_thoughts,
        rollout_screenshots=rollout_screenshots,
        active=active,
    )


def rollout_all_candidates(
    agent,
    proposed_actions: List[Dict],
    *,
    valid_responses: Optional[List[str]] = None,
    obs: Optional[Dict] = None,
    current_step_tokens_ref: Optional[Dict] = None,
    policy_tokens_ref: Optional[Dict] = None,
    grounding_tokens_ref: Optional[Dict] = None,
) -> Tuple[List, List[Optional[bytes]], bool]:
    """Execute all candidates and capture next-state screenshots/trajectories.

    When rollout_depth == 1:
        Returns (List[List[Tuple[str, Optional[bytes]]]], use_chaining)
        Each trajectory has one element: [(action, screenshot)].
    When rollout_depth > 1:
        Each trajectory has up to depth elements:
        [(action_h0, screenshot_h0), (action_h1, screenshot_h1), ...].

    Parallel rollout keeps each candidate VM alive across horizon steps and
    executes follow-up actions on the same VM before returning trajectories.
    """
    n_candidates = len(proposed_actions)
    # The CLI flag wires _parallel_mgr. If present, use it for candidate sets
    # where parallelism can help; keep single-candidate rollout on the main VM.
    use_parallel = agent._parallel_mgr is not None and n_candidates > 1
    supports_chaining = False
    depth = agent._get_rollout_depth()

    # Per-candidate grounded pyautogui code (list per horizon step).
    # Populated by rollout_single_action in the serial path; for parallel
    # rollout we fall back to the raw ACI action string (parallel path does
    # not individually ground candidates — see warning below).
    agent._gt_grounded_actions_last: List[List[str]] = [[] for _ in range(n_candidates)]
    agent._gt_rollout_actions_last: List[List[str]] = [
        [str(pa.get("action", "") or "")] for pa in proposed_actions
    ]
    agent._gt_rollout_thoughts_last: List[List[str]] = [
        [str(pa.get("rationale", "") or "")] for pa in proposed_actions
    ]
    # Reset per-step candidate timing accumulator.
    agent._rollout_candidate_timings = [None] * n_candidates
    agent._rollout_manager_timings = make_parallel_manager_timing()
    agent._candidate_horizon_failed = [False] * n_candidates
    agent._horizon_pool_invalidated = False

    if use_parallel:
        logger.info("GT-Rollout: parallel rollout of %d candidates", n_candidates)
        if depth > 1:
            logger.info(
                "GT-Rollout: parallel multi-horizon rollout enabled (depth=%d)",
                depth,
            )
        agent._candidate_grounding_failed = [False] * n_candidates
        grounded_actions = prepare_parallel_grounded_actions(
            agent,
            proposed_actions,
            valid_responses,
            obs,
            current_step_tokens_ref=current_step_tokens_ref,
            grounding_tokens_ref=grounding_tokens_ref,
        )

        # defer_cleanup=True keeps VMs alive. For depth=1 this enables
        # chain_from_best(); for depth>1 it lets the horizon loop continue on
        # the same candidate VMs.
        # Warm pool is an ALTERNATIVE cross-step optimization that reuses
        # live QEMU processes via loadvm; it registers VMs in the finally
        # block of rollout() only when defer_cleanup is False. The two
        # paths are mutually exclusive for depth=1. For depth>1, defer first
        # and register warm-pool ownership after the full horizon finishes.
        warm_pool_on = getattr(agent._parallel_mgr, "warm_pool_enabled", False)
        supports_chaining = bool(
            getattr(agent._parallel_mgr, "supports_chaining", lambda: True)()
        )
        keep_vms_for_horizon = depth > 1
        agent._parallel_mgr._horizon_capture_failures = [False] * n_candidates
        rollout_captures = agent._parallel_mgr.rollout(
            grounded_actions,
            agent._snapshot_mgr,
            defer_cleanup=(
                keep_vms_for_horizon or (not warm_pool_on and supports_chaining)
            ),
        )
        _sync_parallel_manager_timing(agent)
        execution_failures = _merge_parallel_candidate_execution_failures(
            agent, n_candidates
        )
        normalized_captures = []
        for idx in range(n_candidates):
            capture = (
                rollout_captures[idx]
                if isinstance(rollout_captures, (list, tuple))
                and idx < len(rollout_captures)
                else None
            )
            if not _valid_horizon_capture(capture):
                if not execution_failures[idx]:
                    _record_horizon_capture_failure(
                        agent,
                        idx,
                        "initial horizon state0/post or short result",
                    )
                capture = (None, None, {"horizon_capture_failed": True})
            normalized_captures.append(capture)
        rollout_captures = normalized_captures
        _sync_horizon_execution_failures(agent)
        if _horizon_capture_failed(agent):
            _invalidate_horizon_pool(agent, "initial horizon capture failure")
            for idx, failed in enumerate(agent._candidate_horizon_failed):
                if failed:
                    execution_failures[idx] = True
        pre_action_screenshots = [capture[0] for capture in rollout_captures]
        # Store per-candidate timing from parallel workers.
        for j, capture in enumerate(rollout_captures):
            if len(capture) > 2 and capture[2] is not None:
                _merge_candidate_timing(agent, j, capture[2])
        if all(execution_failures):
            supports_chaining = False
        # Record any parallel rollout VM drift from the policy observation.
        for j, state0 in enumerate(pre_action_screenshots):
            _assert_state0_matches_obs(
                agent,
                state0,
                obs,
                j,
                context="parallel-candidate-vs-main",
                strict=not getattr(agent, "_has_open_tabs", False),
            )
        # Wrap single screenshots into trajectory format; keep the ORIGINAL
        # (ungrounded) ACI string in the trajectory so the judge sees the
        # high-level intent, matching the serial path's behavior.
        trajectories = [
            []
            if execution_failures[i]
            else [(proposed_actions[i].get("action", ""), capture[1])]
            for i, capture in enumerate(rollout_captures)
        ]
        if depth > 1:
            if not _horizon_capture_failed(agent):
                _extend_parallel_horizon(
                    agent,
                    trajectories,
                    depth=depth,
                    initial_screenshot=(
                        obs.get("screenshot") if isinstance(obs, dict) else None
                    ),
                    current_step_tokens_ref=current_step_tokens_ref,
                    policy_tokens_ref=policy_tokens_ref,
                    grounding_tokens_ref=grounding_tokens_ref,
                )
            _sync_parallel_manager_timing(agent)
            supports_chaining = False
            if warm_pool_on and not _horizon_capture_failed(agent):
                finalize = getattr(
                    agent._parallel_mgr,
                    "finalize_after_parallel_horizon",
                    None,
                )
                if finalize is not None:
                    try:
                        finalized = finalize()
                        _sync_parallel_manager_timing(agent)
                        if finalized is False and (
                            getattr(agent._parallel_mgr, "_warm_pool", None) is not None
                            or bool(getattr(agent._parallel_mgr, "_rollout_pids", None))
                        ):
                            _invalidate_horizon_pool(
                                agent, "parallel horizon finalization incomplete"
                            )
                    except BaseException as exc:
                        _invalidate_horizon_pool(
                            agent, "parallel horizon finalization failure"
                        )
                        logger.error(
                            "GT-Rollout: failed to finalize parallel horizon "
                            "warm pool: %s",
                            exc,
                        )
                        raise
    else:
        trajectories: List[List[Tuple[str, Optional[bytes]]]] = []
        pre_action_screenshots: List[Optional[bytes]] = []
        agent._candidate_grounding_failed = [False] * n_candidates
        for j in range(n_candidates):
            logger.info(
                "GT-Rollout: rolling out candidate %d/%d (serial, depth=%d)",
                j + 1,
                n_candidates,
                depth,
            )
            vr = (
                valid_responses[j]
                if valid_responses and j < len(valid_responses)
                else None
            )
            trajectory, state0_screenshot = rollout_single_action(
                agent,
                proposed_actions[j],
                j,
                valid_response=vr,
                obs=obs,
                current_step_tokens_ref=current_step_tokens_ref,
                policy_tokens_ref=policy_tokens_ref,
                grounding_tokens_ref=grounding_tokens_ref,
                is_last=(j == n_candidates - 1),
            )
            trajectories.append(trajectory)
            pre_action_screenshots.append(state0_screenshot)

    return trajectories, pre_action_screenshots, use_parallel and supports_chaining
