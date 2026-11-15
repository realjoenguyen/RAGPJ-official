"""Serial rollout execution for a single candidate action."""

from __future__ import annotations

import logging
import os
import time
from typing import Dict, List, Optional, Tuple

from desktop_env.controllers.settle import (
    _is_gimp_file_open_confirmation,
    _is_vscode_add_folder_action,
    adaptive_settle,
)
from desktop_env.controllers.libreoffice_loading import (
    build_libreoffice_loading_check,
)
from mm_agents.gta1.agent_helpers import extract_thought
from mm_agents.gta1.gt_rollout.browser_settle import (
    BROWSER_EXTENDED_SETTLE_MAX_S,
    _build_browser_loading_tracker,
    _prime_browser_loading_tracker,
)
from mm_agents.gta1.gt_rollout.grounding import (
    _eval_grounded_action,
    _needs_grounding,
    _reset_aci_coordinates,
    ground_candidate,
)
from mm_agents.gta1.gt_rollout.records import (
    _store_candidate_timing,
    _store_rollout_actions,
    _store_rollout_thoughts,
)
from mm_agents.gta1.gt_rollout.state_checks import (
    _assert_state0_matches_obs,
    _capture_current_screenshot,
    loadvm_state0_assertions_enabled,
)
from mm_agents.gta1.gt_rollout.snapshot import (
    _async_last_loadvm_enabled,
    _maybe_kill_network_service,
    _maybe_probe_timeticks,
    start_async_last_loadvm,
    wait_for_vm_recovery,
)
from mm_agents.gta1.gt_rollout.parallel.shared import make_candidate_timing
from mm_agents.gta1.gt_rollout.horizon import (
    policy_single_action as _horizon_policy_single_action,
)

logger = logging.getLogger("desktopenv.agent")


def _prepare_horizon_action_for_eval(
    agent,
    action_code: str,
    latest_screenshot: Optional[bytes],
    action_idx: int,
    current_step_tokens_ref: Optional[Dict] = None,
    grounding_tokens_ref: Optional[Dict] = None,
) -> bool:
    """Ground a follow-up horizon action against the latest rollout state."""
    _reset_aci_coordinates(agent)
    if not _needs_grounding(action_code):
        return True
    if latest_screenshot is None:
        logger.warning(
            "GT-Rollout: candidate %d horizon action needs grounding but has no screenshot: %s",
            action_idx,
            action_code[:100],
        )
        return False
    horizon_obs = {"screenshot": latest_screenshot}
    return ground_candidate(
        agent,
        action_code,
        horizon_obs,
        current_step_tokens_ref=current_step_tokens_ref,
        grounding_tokens_ref=grounding_tokens_ref,
    )


def _retry_horizon_action(
    agent,
    *,
    action_idx: int,
    horizon_index: int,
    latest_screenshot: Optional[bytes],
    initial_screenshot: Optional[bytes],
    rollout_actions: List[str],
    rollout_thoughts: List[str],
    rollout_screenshots: List[bytes],
    bad_action: str,
    error: Exception | str,
    current_step_tokens_ref: Optional[Dict] = None,
    policy_tokens_ref: Optional[Dict] = None,
) -> Optional[Tuple[str, str]]:
    if latest_screenshot is None:
        return None
    retry_error = (
        "The previous horizon policy action was invalid and was not executed.\n"
        f"Invalid action: {bad_action}\n"
        f"Error: {error}\n"
        "Generate a replacement action using the exact supported method "
        "signatures. For typing, use agent.type(text=..., overwrite=..., "
        "enter=...) only when current keyboard focus is known and unchanged; "
        "otherwise use agent.type(element_description=..., text=..., "
        "overwrite=..., enter=...). Never use instruction=...."
    )
    logger.info(
        "GT-Rollout: retrying horizon policy for candidate %d horizon %d after invalid action",
        action_idx,
        horizon_index,
    )
    return _horizon_policy_single_action(
        agent,
        latest_screenshot=latest_screenshot,
        initial_screenshot=initial_screenshot,
        rollout_actions=list(rollout_actions),
        rollout_thoughts=list(rollout_thoughts[: len(rollout_actions)]),
        rollout_screenshots=list(rollout_screenshots),
        horizon_index=horizon_index,
        candidate_idx=action_idx,
        retry_error=retry_error,
        current_step_tokens_ref=current_step_tokens_ref,
        policy_tokens_ref=policy_tokens_ref,
    )


def _replace_pending_horizon_thought(
    rollout_thoughts: List[str],
    rollout_actions: List[str],
    replacement_thought: str,
) -> None:
    pending_idx = len(rollout_actions)
    if pending_idx < len(rollout_thoughts):
        rollout_thoughts[pending_idx] = replacement_thought
    else:
        rollout_thoughts.append(replacement_thought)


def _new_serial_candidate_timing() -> Dict:
    """Keep serial timing keys while sharing the common timing defaults."""
    timing = make_candidate_timing()
    for key in (
        "ui_settle_checks",
        "ui_settle_mode",
        "state0_wait_s",
        "state0_settle_s",
        "action_transport",
    ):
        timing.pop(key, None)
    timing.update(
        {
            "ss_capture_s": 0.0,
            "ss_encode_s": 0.0,
            "ss_net_s": 0.0,
            "ss_pre_sleep_s": 0.0,
            "ss_retry_sleep_s": 0.0,
            "ss_failed_http_s": 0.0,
            "ss_fallback_s": 0.0,
            "ss_attempts": 0,
        }
    )
    return timing


def _capture_serial_screenshot(agent, ct: Dict) -> Optional[bytes]:
    """Capture a rollout screenshot and fold in controller phase timings."""
    started = time.time()
    rollout_screenshot = getattr(agent._controller, "get_screenshot_rollout", None)
    if rollout_screenshot is not None:
        screenshot = rollout_screenshot()
    elif getattr(agent, "_fast_screenshot", False):
        fast_screenshot = getattr(agent._controller, "get_screenshot_fast", None)
        screenshot = (
            fast_screenshot() if fast_screenshot else agent._controller.get_screenshot()
        )
    else:
        screenshot = agent._controller.get_screenshot()
    ct["screenshot_s"] += time.time() - started

    screenshot_timing = getattr(agent._controller, "last_screenshot_timing", None)
    if isinstance(screenshot_timing, dict):
        ct["ss_capture_s"] += screenshot_timing.get("capture_s", 0.0)
        ct["ss_encode_s"] += screenshot_timing.get("encode_s", 0.0)
        ct["ss_net_s"] += screenshot_timing.get("net_s", 0.0)
        ct["ss_pre_sleep_s"] += screenshot_timing.get("pre_sleep_s", 0.0)
        ct["ss_retry_sleep_s"] += screenshot_timing.get("retry_sleep_s", 0.0)
        ct["ss_failed_http_s"] += screenshot_timing.get("failed_http_s", 0.0)
        ct["ss_fallback_s"] += screenshot_timing.get("fallback_s", 0.0)
        ct["ss_attempts"] += int(screenshot_timing.get("attempts", 0) or 0)
    return screenshot


def _restore_serial_state(agent, ct: Dict, *, probe_label: str) -> None:
    """Restore the serial candidate snapshot and repair its connections."""
    started = time.time()
    agent._snapshot_mgr.loadvm(agent._snapshot_name)
    ct["loadvm_s"] += time.time() - started

    started = time.time()
    if hasattr(agent._controller, "close_connections"):
        agent._controller.close_connections()
    ct["post_loadvm_s"] += time.time() - started

    started = time.time()
    wait_for_vm_recovery(
        agent,
        snapshot_mgr=agent._snapshot_mgr,
        snapshot_name=agent._snapshot_name,
    )
    ct["recovery_s"] += time.time() - started

    started = time.time()
    _maybe_kill_network_service(agent)
    _maybe_probe_timeticks(agent, probe_label)
    ct["post_loadvm_s"] += time.time() - started


def _run_serial_horizon(
    agent,
    *,
    action_code: str,
    pre_grounded: Optional[str],
    depth: int,
    action_idx: int,
    obs_screenshot: Optional[bytes],
    rollout_actions: List[str],
    rollout_thoughts: List[str],
    rollout_screenshots: List[bytes],
    trajectory: List[Tuple[str, Optional[bytes]]],
    ct: Dict,
    current_step_tokens_ref: Optional[Dict],
    policy_tokens_ref: Optional[Dict],
    grounding_tokens_ref: Optional[Dict],
) -> None:
    """Run serial horizon steps, mutating the supplied trajectory state."""
    current_action = action_code
    for h in range(depth):
        # Evaluate the ACI call locally (e.g. agent.click(instruction=...))
        # to produce a pyautogui action dict, then execute it on the VM.
        # Sending the raw agent.click(...) string to the remote Python
        # interpreter would fail: `agent` is a client-side object only.
        # This mirrors base GTA1Agent.predict() line ~690: eval(plan_code).
        evaluated = None
        if pre_grounded and h == 0:
            # Reuse mode: skip eval, use cached pyautogui code directly
            evaluated = pre_grounded
        else:
            latest_screenshot = trajectory[-1][1] if h > 0 and trajectory else None
            retry_used = False
            stop_trajectory = False
            while True:
                if h > 0:
                    _horizon_needs_grounding = _needs_grounding(current_action)
                    _t_horizon_grounding = time.time()
                    grounding_ok = _prepare_horizon_action_for_eval(
                        agent,
                        current_action,
                        latest_screenshot,
                        action_idx,
                        current_step_tokens_ref=current_step_tokens_ref,
                        grounding_tokens_ref=grounding_tokens_ref,
                    )
                    if _horizon_needs_grounding:
                        ct["grounding_s"] += time.time() - _t_horizon_grounding
                    if not grounding_ok:
                        retry = None
                        if not retry_used:
                            _t_retry_policy = time.time()
                            retry = _retry_horizon_action(
                                agent,
                                action_idx=action_idx,
                                horizon_index=h,
                                latest_screenshot=latest_screenshot,
                                initial_screenshot=obs_screenshot,
                                rollout_actions=rollout_actions,
                                rollout_thoughts=rollout_thoughts,
                                rollout_screenshots=rollout_screenshots,
                                bad_action=current_action,
                                error="grounding failed",
                                current_step_tokens_ref=current_step_tokens_ref,
                                policy_tokens_ref=policy_tokens_ref,
                            )
                            ct["policy_s"] += time.time() - _t_retry_policy
                        if retry:
                            current_action, retry_thought = retry
                            _replace_pending_horizon_thought(
                                rollout_thoughts, rollout_actions, retry_thought
                            )
                            _store_rollout_thoughts(
                                agent, action_idx, rollout_thoughts
                            )
                            retry_used = True
                            continue
                        logger.warning(
                            "GT-Rollout: candidate %d horizon action grounding failed; "
                            "stopping trajectory at horizon %d",
                            action_idx,
                            h,
                        )
                        agent._candidate_grounding_failed[action_idx] = True
                        stop_trajectory = True
                        break
                try:
                    # Candidate strings are ACI calls like `agent.click(...)`.
                    # Give eval an explicit namespace that maps `agent` to the ACI
                    # object; Python auto-injects __builtins__ so str()/int()/etc.
                    # remain available. Matches the original in-class behavior
                    # where `agent = self.agent` was a local in the eval frame.
                    _t_eval = time.time()
                    evaluated = _eval_grounded_action(agent, current_action)
                    ct["eval_s"] += time.time() - _t_eval
                    break
                except Exception as e:
                    ct["eval_s"] += time.time() - _t_eval
                    retry = None
                    if h > 0 and not retry_used:
                        _t_retry_policy = time.time()
                        retry = _retry_horizon_action(
                            agent,
                            action_idx=action_idx,
                            horizon_index=h,
                            latest_screenshot=latest_screenshot,
                            initial_screenshot=obs_screenshot,
                            rollout_actions=rollout_actions,
                            rollout_thoughts=rollout_thoughts,
                            rollout_screenshots=rollout_screenshots,
                            bad_action=current_action,
                            error=e,
                            current_step_tokens_ref=current_step_tokens_ref,
                            policy_tokens_ref=policy_tokens_ref,
                        )
                        ct["policy_s"] += time.time() - _t_retry_policy
                    if retry:
                        current_action, retry_thought = retry
                        _replace_pending_horizon_thought(
                            rollout_thoughts, rollout_actions, retry_thought
                        )
                        _store_rollout_thoughts(agent, action_idx, rollout_thoughts)
                        retry_used = True
                        continue
                    logger.warning(
                        "GT-Rollout: eval of candidate action failed: %s (%s)",
                        current_action[:100],
                        e,
                    )
                    trajectory.append((current_action, None))
                    rollout_actions.append(current_action)
                    _store_rollout_actions(agent, action_idx, rollout_actions)
                    _store_rollout_thoughts(agent, action_idx, rollout_thoughts)
                    stop_trajectory = True
                    break
            if stop_trajectory:
                break

        # ACI methods return a pyautogui code string (e.g.
        # "import pyautogui; pyautogui.click(x=500, y=300)") — or a
        # sentinel like "DONE"/"WAIT"/"FAIL"/"CALL_HUMAN:..." for
        # terminal actions. Send code strings to the VM's Python
        # interpreter; skip sentinels (no state change to capture).
        _allow_gimp_checkerboard_recovery = False
        _allow_vscode_modal_recovery = False
        if (
            isinstance(evaluated, str)
            and evaluated.strip()
            not in (
                "WAIT",
                "FAIL",
                "DONE",
            )
            and not evaluated.startswith("CALL_HUMAN:")
        ):
            logger.info(
                "GT-Rollout: candidate %d dispatching grounded action: %s",
                action_idx,
                evaluated.replace("\n", " ")[:300],
            )
            _t_active_window = time.time()
            pre_win = agent._controller.get_active_window_name()
            ct["active_window_s"] += time.time() - _t_active_window
            logger.info(
                "GT-Rollout: candidate %d active window BEFORE action: %r",
                action_idx,
                pre_win,
            )
            _allow_gimp_checkerboard_recovery = _is_gimp_file_open_confirmation(
                evaluated, pre_win
            )
            _allow_vscode_modal_recovery = _is_vscode_add_folder_action(
                evaluated, pre_win
            )
            # Record the grounded pyautogui code for this candidate's
            # horizon step so traj.jsonl can persist it for later replay.
            try:
                agent._gt_grounded_actions_last[action_idx].append(evaluated)
            except (AttributeError, IndexError):
                pass
            _pre_action_loading_tracker = None
            _pre_action_readiness_tracker = None
            if getattr(agent, "_adaptive_settle_per_step", True):
                _t_loading = time.time()
                _pre_action_loading_tracker = _prime_browser_loading_tracker(agent)
                _pre_action_readiness_tracker = build_libreoffice_loading_check(
                    agent._controller
                )
                ct["loading_tracker_s"] += time.time() - _t_loading
            _t_exec = time.time()
            execution_result = agent._controller.execute_python_command(evaluated)
            ct["action_exec_s"] += time.time() - _t_exec
            if execution_result is None:
                raise RuntimeError("Python command execution failed")
            if isinstance(execution_result, dict):
                returncode = execution_result.get("returncode")
                if returncode is not None and returncode != 0:
                    raise RuntimeError(
                        "Python command execution failed with "
                        f"returncode={returncode}"
                    )
            _t_active_window = time.time()
            post_win = agent._controller.get_active_window_name()
            ct["active_window_s"] += time.time() - _t_active_window
            logger.info(
                "GT-Rollout: candidate %d active window AFTER action: %r",
                action_idx,
                post_win,
            )
        else:
            logger.info(
                "GT-Rollout: candidate %d skipped dispatch (sentinel/non-str): %r",
                action_idx,
                evaluated if not isinstance(evaluated, str) else evaluated[:80],
            )
            try:
                agent._gt_grounded_actions_last[action_idx].append(
                    evaluated if isinstance(evaluated, str) else repr(evaluated)
                )
            except (AttributeError, IndexError):
                pass
            _pre_action_loading_tracker = None
            _pre_action_readiness_tracker = None
        _t_settle = time.time()
        if getattr(agent, "_adaptive_settle_per_step", True):
            # agent.open() has a silent launch window; the shared settle
            # path waits for a substantial visual change before accepting
            # stable frames, capped by the app-launch budget.
            _is_app_launch = "agent.open(" in current_action
            _loading_tracker = _pre_action_loading_tracker
            if _loading_tracker is None:
                _t_loading = time.time()
                _loading_tracker = _build_browser_loading_tracker(agent)
                ct["loading_tracker_s"] += time.time() - _t_loading
            _settle_s, _settle_checks = adaptive_settle(
                agent._controller,
                loading_check=_loading_tracker,
                readiness_check=_pre_action_readiness_tracker,
                extended_max_s=(
                    BROWSER_EXTENDED_SETTLE_MAX_S
                    if _loading_tracker is not None
                    else None
                ),
                is_app_launch=_is_app_launch,
                allow_gimp_checkerboard_recovery=(
                    _allow_gimp_checkerboard_recovery
                ),
                allow_vscode_modal_recovery=_allow_vscode_modal_recovery,
            )
            _settle_wall_s = time.time() - _t_settle
            ct["ui_settle_s"] += _settle_wall_s
            ct["ui_settle_steps_s"].append(_settle_wall_s)
            logger.info(
                "GT-Rollout: candidate %d %ssettle: elapsed=%.2fs checks=%d",
                action_idx,
                "app-launch adaptive " if _is_app_launch else "adaptive ",
                _settle_s,
                _settle_checks,
            )
        else:
            # Fixed-sleep fallback: mirror main VM's env.step(pause=...)
            # so rollout and live captures stay timing-symmetric even
            # when adaptive polling is disabled.
            _fixed_sleep_s = float(os.environ.get("GT_FIXED_SETTLE_S", "2.0"))
            time.sleep(_fixed_sleep_s)
            _settle_wall_s = time.time() - _t_settle
            ct["ui_settle_s"] += _settle_wall_s
            ct["ui_settle_steps_s"].append(_settle_wall_s)
            logger.info(
                "GT-Rollout: candidate %d fixed settle: elapsed=%.2fs",
                action_idx,
                _fixed_sleep_s,
            )

        screenshot = _capture_serial_screenshot(agent, ct)
        trajectory.append((current_action, screenshot))
        rollout_actions.append(current_action)
        _store_rollout_actions(agent, action_idx, rollout_actions)
        if screenshot is not None:
            rollout_screenshots.append(screenshot)
        _store_rollout_thoughts(agent, action_idx, rollout_thoughts)

        # Capture VLC video rect alongside the screenshot — needed by
        # STATE1 check to mask video-frame drift. Overwritten on each
        # horizon step so the final entry corresponds to the last step.
        _t_vlc_rect = time.time()
        try:
            _get_rect = getattr(agent._controller, "get_vlc_video_rect", None)
            if _get_rect is not None:
                _rects = getattr(agent, "_gt_rollout_vlc_rects_last", None)
                if _rects is None:
                    _rects = {}
                    agent._gt_rollout_vlc_rects_last = _rects
                _rects[action_idx] = _get_rect()
        except Exception as _rect_err:
            logger.debug(
                "GT-Rollout: vlc_rect capture failed for candidate %d: %s",
                action_idx,
                _rect_err,
            )
        finally:
            ct["vlc_rect_s"] += time.time() - _t_vlc_rect

        # If this isn't the last horizon step and action is terminal, stop
        if current_action.strip() in ("WAIT", "FAIL", "DONE"):
            break
        if (
            "agent.done(" in current_action
            or "agent.fail(" in current_action
            or "agent.answer(" in current_action
        ):
            break

        # For deeper horizons: call policy to get next best action
        if h < depth - 1 and screenshot is not None:
            _t_horizon_policy = time.time()
            result = _horizon_policy_single_action(
                agent,
                latest_screenshot=screenshot,
                initial_screenshot=obs_screenshot,
                rollout_actions=rollout_actions,
                rollout_thoughts=rollout_thoughts,
                rollout_screenshots=rollout_screenshots,
                horizon_index=h + 1,
                candidate_idx=action_idx,
                current_step_tokens_ref=current_step_tokens_ref,
                policy_tokens_ref=policy_tokens_ref,
            )
            ct["policy_s"] += time.time() - _t_horizon_policy
            if not result:
                break
            next_action, next_thought = result
            rollout_thoughts.append(next_thought)
            _store_rollout_thoughts(agent, action_idx, rollout_thoughts)
            current_action = next_action


def rollout_single_action(
    agent,
    action_dict: Dict,
    action_idx: int,
    *,
    valid_response: Optional[str] = None,
    obs: Optional[Dict] = None,
    current_step_tokens_ref: Optional[Dict] = None,
    policy_tokens_ref: Optional[Dict] = None,
    grounding_tokens_ref: Optional[Dict] = None,
    is_last: bool = False,
) -> Tuple[List[Tuple[str, Optional[bytes]]], Optional[bytes]]:
    """Execute one candidate action on the VM, capture screenshot(s), restore.

    For depth=1: execute action → screenshot → loadvm.
    For depth>1: execute action → screenshot → policy_only(screenshot) →
                 execute next action → screenshot → ... → loadvm.

    Returns a trajectory: list of (action_code, screenshot_bytes) tuples.
    On failure, returns a single-element list with (action, None).
    """
    # Per-candidate sub-phase timing accumulator.
    ct = _new_serial_candidate_timing()

    action_code = action_dict.get("action", "")
    rollout_actions: List[str] = []
    initial_thought = str(action_dict.get("rationale", "") or "")
    if not initial_thought and valid_response:
        initial_thought = extract_thought(valid_response)
    rollout_thoughts: List[str] = [initial_thought]
    rollout_screenshots: List[bytes] = []
    _store_rollout_actions(agent, action_idx, rollout_actions)
    _store_rollout_thoughts(agent, action_idx, rollout_thoughts)

    if not agent._controller or not agent._snapshot_mgr:
        logger.warning("GT-Rollout: no controller or snapshot manager")
        ct["skipped"] = True
        _store_candidate_timing(agent, action_idx, ct)
        _store_rollout_actions(agent, action_idx, [action_code] if action_code else [])
        _store_rollout_thoughts(agent, action_idx, rollout_thoughts)
        return [(action_code, None)], None

    pre_grounded = action_dict.get("pre_grounded")
    # Use obs screenshot as canonical State 0 for early returns too.
    obs_screenshot = obs.get("screenshot") if isinstance(obs, dict) else None
    if not action_code or action_code.strip() in ("WAIT", "FAIL", "DONE"):
        state0_screenshot = obs_screenshot or _capture_current_screenshot(agent, obs)
        ct["skipped"] = True
        _store_candidate_timing(agent, action_idx, ct)
        _store_rollout_actions(agent, action_idx, [action_code] if action_code else [])
        _store_rollout_thoughts(agent, action_idx, rollout_thoughts)
        return [(action_code, state0_screenshot)], state0_screenshot

    # Terminal ACI actions — skip rollout entirely: executing them on the
    # VM has no meaningful "next state" to judge, and they don't mutate the
    # screen in a way that's worth capturing or loadvm-restoring.
    if (
        "agent.done(" in action_code
        or "agent.fail(" in action_code
        or "agent.answer(" in action_code
    ):
        state0_screenshot = obs_screenshot or _capture_current_screenshot(agent, obs)
        logger.info(
            "GT-Rollout: skipping terminal candidate %d (%s)",
            action_idx,
            action_code[:80],
        )
        ct["skipped"] = True
        _store_candidate_timing(agent, action_idx, ct)
        _store_rollout_actions(agent, action_idx, [action_code] if action_code else [])
        _store_rollout_thoughts(agent, action_idx, rollout_thoughts)
        return [(action_code, None)], state0_screenshot

    depth = agent._get_rollout_depth()
    trajectory: List[Tuple[str, Optional[bytes]]] = []

    # Ground the candidate so agent.type(element_description=...) resolves to
    # real pixel coordinates. Without this, the action wrappers read stale/empty
    # coords1/coords2 and no-op (or crash).
    #
    # Skip grounding entirely for actions that don't consume coordinates
    # (hotkey, key, wait, done, fail). Otherwise a parse failure on the
    # valid_response wrapper would silently turn these into a no-op rollout
    # (returns the before-action screenshot), even though the action itself
    # could have executed fine.
    if pre_grounded:
        # Reuse mode: skip grounding + eval, use cached pyautogui code
        logger.info("GT-Rollout: candidate %d using pre-grounded action", action_idx)
    else:
        _reset_aci_coordinates(agent)
        candidate_needs_grounding = _needs_grounding(action_code)
        if candidate_needs_grounding and valid_response is not None and obs is not None:
            _t_ground = time.time()
            grounding_ok = ground_candidate(
                agent,
                valid_response,
                obs,
                current_step_tokens_ref=current_step_tokens_ref,
                grounding_tokens_ref=grounding_tokens_ref,
            )
            ct["grounding_s"] = time.time() - _t_ground
            if not grounding_ok:
                # Grounding failed: reuse the current (before-action) screenshot as
                # the candidate's "next state" so the judge still has something to
                # look at. The judge will see no visible change, which correctly
                # reflects that the action could not be applied.
                logger.warning(
                    "GT-Rollout: candidate %d grounding failed; reusing current screenshot as fallback",
                    action_idx,
                )
                agent._candidate_grounding_failed[action_idx] = True
                fallback = obs_screenshot or _capture_current_screenshot(agent, obs)
                _store_candidate_timing(agent, action_idx, ct)
                _store_rollout_actions(
                    agent, action_idx, [action_code] if action_code else []
                )
                _store_rollout_thoughts(agent, action_idx, rollout_thoughts)
                return [(action_code, fallback)], fallback

    if action_idx == 0:
        logger.info("GT-Rollout: restoring snapshot before first serial candidate")
        _restore_serial_state(
            agent,
            ct,
            probe_label="pre-first-candidate-loadvm",
        )

    # Capture live screenshot for mismatch detection, but always use
    # obs["screenshot"] as canonical State 0.  The policy made its decision
    # based on obs, so the judge must see the same starting state.
    _assert_loadvm_state0 = loadvm_state0_assertions_enabled()
    _skip_state0 = (
        os.environ.get("GT_ROLLOUT_SKIP_STATE0_VERIFY", "1") == "1"
        and not _assert_loadvm_state0
    )
    if action_idx == 0 and _assert_loadvm_state0:
        logger.info(
            "GT-Rollout: loadvm State0 assertion enabled; capturing restored "
            "State0 screenshots"
        )
    if _skip_state0:
        # Trust obs screenshot as State 0 without verification.
        obs_screenshot = obs.get("screenshot") if isinstance(obs, dict) else None
        state0_screenshot = obs_screenshot
    else:
        _t_s0 = time.time()
        live_screenshot = _capture_current_screenshot(agent, obs)
        ct["state0_capture_s"] = time.time() - _t_s0
        _t_assert = time.time()
        _assert_state0_matches_obs(
            agent,
            live_screenshot,
            obs,
            action_idx,
            context="pre-action",
            strict=not getattr(agent, "_has_open_tabs", False),
        )
        ct["state_assert_s"] += time.time() - _t_assert
        # Use obs screenshot as canonical State 0 (what the policy saw).
        obs_screenshot = obs.get("screenshot") if isinstance(obs, dict) else None
        state0_screenshot = obs_screenshot if obs_screenshot else live_screenshot

    try:
        _run_serial_horizon(
            agent,
            action_code=action_code,
            pre_grounded=pre_grounded,
            depth=depth,
            action_idx=action_idx,
            obs_screenshot=obs_screenshot,
            rollout_actions=rollout_actions,
            rollout_thoughts=rollout_thoughts,
            rollout_screenshots=rollout_screenshots,
            trajectory=trajectory,
            ct=ct,
            current_step_tokens_ref=current_step_tokens_ref,
            policy_tokens_ref=policy_tokens_ref,
            grounding_tokens_ref=grounding_tokens_ref,
        )
        # Serial+cold optimization: for the LAST candidate, overlap
        # loadvm+recovery with the Judge LLM call (~2-5s savings/step).
        # Skip async path when state0/loadvm assertions are on (needs inline
        # post-loadvm screenshot) or when a parallel manager is wired up (warm
        # pool / multi-VM rollout has its own cleanup semantics).
        async_ok = (
            is_last
            and _skip_state0
            and agent._parallel_mgr is None
            and _async_last_loadvm_enabled()
        )
        if async_ok:
            start_async_last_loadvm(agent)
            # loadvm_s/recovery_s for the last candidate are tracked out-of-band
            # on agent._async_last_loadvm_bg_elapsed / _wait_s and exposed via
            # rollout_sub_timings in select.py after the Judge call.
        else:
            _restore_serial_state(agent, ct, probe_label="post-loadvm")

            # Verify post-loadvm state matches obs (catch savevm/loadvm drift).
            if not _skip_state0:
                _t_s0 = time.time()
                post_loadvm_screenshot = _capture_current_screenshot(agent)
                ct["state0_capture_s"] += time.time() - _t_s0
                if not getattr(agent, "_has_open_tabs", False):
                    _t_assert = time.time()
                    _assert_state0_matches_obs(
                        agent,
                        post_loadvm_screenshot,
                        obs,
                        action_idx,
                        context="post-loadvm",
                    )
                    ct["state_assert_s"] += time.time() - _t_assert

        _store_candidate_timing(agent, action_idx, ct)
        return trajectory, state0_screenshot
    except Exception as e:
        try:
            from gta1.lifecycle import raise_if_shutdown_requested

            raise_if_shutdown_requested(f"GT-rollout action {action_idx}")
        except ImportError:
            pass
        logger.error(
            "GT-Rollout: action %d failed at horizon %d: %s",
            action_idx,
            len(trajectory),
            e,
        )
        # Try to restore state on error
        _restore_failed = False
        try:
            # If the original failure was a QEMU monitor timeout, the telnet
            # socket is desynced — reset it so the retry reads a fresh
            # buffer instead of the cursor-echo tail of the stuck call.
            if hasattr(agent._snapshot_mgr, "_reconnect"):
                try:
                    agent._snapshot_mgr._reconnect()
                except Exception as reconn_err:
                    logger.warning(
                        "GT-Rollout: monitor reconnect before restore failed: %s",
                        reconn_err,
                    )
            # Extend loadvm timeout for recovery path: under a savevm storm
            # the monitor can be busy clearing background work for >60s.
            agent._snapshot_mgr.loadvm(agent._snapshot_name, timeout=180.0)
            if hasattr(agent._controller, "close_connections"):
                agent._controller.close_connections()
            wait_for_vm_recovery(
                agent,
                snapshot_mgr=agent._snapshot_mgr,
                snapshot_name=agent._snapshot_name,
            )
        except Exception:
            logger.error("GT-Rollout: failed to restore after error")
            _restore_failed = True
        if _restore_failed:
            # Both the action and VM restore failed — VM is completely dead.
            # Re-raise as InstanceFailedError so the outer worker loop restarts
            # the VM immediately instead of looping through all remaining
            # candidates/steps on an unreachable VM.
            from mm_agents.gta1.utils.errors import InstanceFailedError

            raise InstanceFailedError(
                f"GT-Rollout: VM unreachable and restore failed after action "
                f"{action_idx} error: {e}"
            ) from e
        if not trajectory:
            trajectory.append((action_code, None))
        _store_candidate_timing(agent, action_idx, ct)
        _store_rollout_thoughts(agent, action_idx, rollout_thoughts)
        return trajectory, state0_screenshot
