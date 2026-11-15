"""
GT-Rollout agent: Ground-truth next-state rollout via QEMU snapshots.

Like R-WoM but instead of LLM-imagined next states, executes each candidate
action on the real VM (via savevm/loadvm) and feeds the actual s_{t+1}
screenshot to a judge for selection.

Requires ENABLE_SNAPSHOTS=1 (set by --gt_rollout flag in run_gta.sh).

The implementation is split across ``mm_agents/gta1/gt_rollout/*`` modules;
this file exposes the public class and delegates each method to the
corresponding free function so the class stays small and focused on state.
"""

import copy
import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from mm_agents.gta1.gta1_agent import GTA1Agent
from mm_agents.gta1.gt_rollout.balloon import (
    drop_guest_page_cache,
    get_balloon_target,
)
from mm_agents.gta1.gt_rollout.all_candidates import rollout_all_candidates
from mm_agents.gta1.gt_rollout.grounding import ground_candidate, pre_ground_candidates
from mm_agents.gta1.gt_rollout.io_utils import save_rollout_screenshot
from mm_agents.gta1.gt_rollout.select import (
    _add_display_candidate_timing,
    _attribute_unreported_candidate_wall_time,
    _candidate_rollout_seconds,
    select_candidate,
)
from mm_agents.gta1.gt_rollout.snapshot import (
    cleanup_snapshot_resources,
    discard_async_reference_state0,
    ensure_snapshot_ready,
    get_snapshot_manager_class,
    join_async_last_loadvm,
    start_async_savevm,
    wait_for_vm_recovery,
)
from mm_agents.gta1.gt_rollout.single_action import rollout_single_action
from mm_agents.gta1.gt_rollout.snapshot_safety import (
    SnapshotUnsafeError,
    probe_snapshot_safety,
    reset_snapshot_safety_state,
)
from mm_agents.gta1.gt_rollout.state_checks import assert_state1_matches_expected

logger = logging.getLogger("desktopenv.agent")


class ReuseActionsExhaustedError(RuntimeError):
    """Cached reuse data ran out before the task finished."""


# Backwards-compatible re-export: callers that did
#   from mm_agents.gta1.gta1_agent_gt_rollout import _get_snapshot_manager_class
# keep working.
_get_snapshot_manager_class = get_snapshot_manager_class


class GTA1AgentGTRollout(GTA1Agent):
    """GTA1 agent that uses real VM snapshots for ground-truth next-state rollouts.

    For each step:
      1. savevm (or reuse existing checkpoint if state hasn't changed)
      2. For each candidate action k:
         a. Execute action on VM
         b. Screenshot → s_{t+1}^k
         c. loadvm to restore state
      3. Feed all k next-state screenshots to judge for selection
    """

    def __init__(
        self,
        snapshot_manager=None,
        controller=None,
        server_url: Optional[str] = None,
        reuse_allow_live_fallback: bool = False,
        **kwargs,
    ):
        super().__init__(**kwargs)
        # Rollouts already ground every candidate; see gt_rollout/select.py.
        self.preground_candidates = False
        self._snapshot_mgr = snapshot_manager
        self._controller = controller  # PythonController for action execution
        self._server_url = server_url  # e.g. http://vmhost1:5015
        # Chrome DevTools Protocol endpoint: (vm_ip, host_forwarded_port)
        # Used by adaptive_settle's loading-check to extend settle when the
        # active browser tab is still navigating.
        self._chromium_endpoint: Optional[Tuple[str, int]] = None
        self._snapshot_name = "gt_rollout_state"
        self._has_active_snapshot = False
        # Task output dir for persisting rollout screenshots (set by setup_gt_rollout_agent)
        self._output_dir: Optional[str] = None
        self._parallel_mgr = None  # ParallelRolloutManager (set externally)
        # Balloon: inflate before savevm to skip free guest pages (0 = disabled)
        # When set to -1, auto-detect from guest memory: max(1500, used + 512)
        self._balloon_target_mb: int = 0
        # Rollout depth: how many steps ahead to simulate (default 1)
        self._rollout_depth: int = 1
        # Fast screenshot: use mss+JPEG instead of pyautogui+PNG (set by worker)
        self._fast_screenshot: bool = False
        # Reuse mode: pre-loaded step data from a previous traj.jsonl
        self._reuse_step_data: Optional[List[Dict]] = None
        self._reuse_allow_live_fallback = bool(reuse_allow_live_fallback)
        self._pending_state0_mismatch_fields: List[Dict[str, object]] = []
        self._pending_state1_mismatch_fields: Optional[Dict[str, object]] = None
        self._snapshot_unsafe_reason: Optional[str] = None
        self._snapshot_safety_probe_s: float = 0.0
        self._snapshot_safety_last_probe = None

        # Async savevm: background thread handle + result state.
        # Populated by start_async_savevm() in snapshot.py, drained by
        # ensure_snapshot_ready() which joins the thread and re-raises
        # any captured error. See GT_ROLLOUT_ASYNC_SAVEVM env var.
        self._async_savevm_thread: Optional[threading.Thread] = None
        self._async_savevm_error: Optional[BaseException] = None
        self._async_savevm_bg_elapsed: float = 0.0
        self._async_savevm_wait_s: float = 0.0
        self._last_savevm_mode: str = "not-run"
        self._last_savevm_actual_s: float = 0.0
        self._last_savevm_wait_s: float = 0.0

        # Async reference State0: load/recover/settle/capture overlaps policy
        # after warm reload has copied immutable main snapshot inputs. The
        # restored main VM remains paused until selection consumes the frame.
        self._async_ref_state0_thread: Optional[threading.Thread] = None
        self._async_ref_state0_error: Optional[BaseException] = None
        self._async_ref_state0_frame = None
        self._async_ref_state0_bg_elapsed: float = 0.0
        self._async_ref_state0_wait_s: float = 0.0
        self._async_ref_state0_pause_requested: bool = False
        self._async_ref_state0_paused: bool = False
        self._async_ref_state0_snapshot_mgr = None

        # Async last-candidate loadvm: overlapped with the Judge LLM. Warm
        # parallel mode pauses the restored main VM until the Judge returns.
        # Populated by start_async_last_loadvm(), drained by
        # join_async_last_loadvm() before State 0 validation/action dispatch.
        # See GT_ROLLOUT_ASYNC_LAST_LOADVM env var.
        self._async_last_loadvm_thread: Optional[threading.Thread] = None
        self._async_last_loadvm_error: Optional[BaseException] = None
        self._async_last_loadvm_bg_elapsed: float = 0.0
        self._async_last_loadvm_wait_s: float = 0.0
        self._async_last_loadvm_pause_after_restore: bool = False
        self._async_last_loadvm_paused: bool = False
        self._async_last_loadvm_snapshot_mgr = None

    # ---------- setters (wire up VM handles after env.reset) ----------

    def set_snapshot_manager(self, mgr) -> None:
        """Set/replace the snapshot manager (call after VM is ready).

        Closes any previously-held manager so its telnet + ssh tunnel don't
        leak. QEMU's monitor chardev is single-client — a leaked connection
        would make the next connect() get 0 bytes until the stale one dies.
        """
        prior = self._snapshot_mgr
        if prior is not None and prior is not mgr:
            try:
                prior.close()
            except Exception as e:
                logger.warning("set_snapshot_manager: prior.close() failed: %s", e)
        self._snapshot_mgr = mgr

    def set_controller(self, controller) -> None:
        """Set/replace the controller (call after VM is ready)."""
        self._controller = controller

    def set_chromium_endpoint(self, vm_ip: str, port: int) -> None:
        """Set the host-side CDP endpoint (vm_ip + forwarded 9222 port).
        Used for detecting whether the active browser tab is still loading."""
        self._chromium_endpoint = (vm_ip, int(port))

    def set_server_url(self, url: str) -> None:
        self._server_url = url

    def set_output_dir(self, output_dir: str) -> None:
        """Set the task result directory for persisting rollout screenshots."""
        self._output_dir = output_dir

    def set_reuse_step_data(self, data: Optional[List[Dict]]) -> None:
        """Load pre-computed actions from a previous run's traj.jsonl.
        Each entry should have 'proposed_actions' and 'gt_rollouts_grounded' keys."""
        self._reuse_step_data = data
        if data is None:
            logger.info("GT-Rollout: cleared reuse data")
        else:
            logger.info("GT-Rollout: loaded %d steps of reuse data", len(data))

    def set_parallel_rollout_manager(self, mgr) -> None:
        """Set the ParallelRolloutManager for k-way parallel execution."""
        prior = self._parallel_mgr
        if prior is not None and prior is not mgr:
            try:
                prior.cleanup_all()
            except Exception as e:
                logger.error(
                    "set_parallel_rollout_manager: prior.cleanup_all() failed: %s",
                    e,
                )
                raise RuntimeError(
                    "cannot replace parallel rollout manager while prior "
                    "resources are still owned"
                ) from e
        self._parallel_mgr = mgr

    def invalidate_warm_pool(self, reason: str = "") -> None:
        """Destroy candidate VMs after any task/control-plane failure."""
        manager = getattr(self, "_parallel_mgr", None)
        if manager is None:
            return
        invalidate = getattr(manager, "invalidate_warm_pool", None)
        try:
            if callable(invalidate):
                invalidate(reason)
            else:
                manager.cleanup_all()
        except Exception as exc:
            logger.warning(
                "GT-Rollout: failed to destroy warm pool after %s: %s",
                reason or "task failure",
                exc,
            )

    # ---------- reset ----------

    def reset(self, *args, **kwargs):
        """Reset agent state between tasks.

        Clears rollout-specific fields (expected next-state screenshot) so they
        don't bleed from the previous task into the new task's step-1 check.
        """
        super().reset(*args, **kwargs)
        self._expected_next_screenshot = None
        self._expected_next_screenshot_idx = None
        self._expected_next_vlc_rect = None
        self._pending_state0_mismatch_fields = []
        self._pending_state1_mismatch_fields = None
        reset_snapshot_safety_state(self)

    def _record_state0_mismatch_fields(self, fields: Dict[str, object]) -> None:
        """Queue STATE0 mismatch fields for the next traj entry."""
        if isinstance(fields, dict) and fields:
            self._pending_state0_mismatch_fields.append(dict(fields))

    def _attach_pending_state0_mismatch(self, out: Dict) -> Dict:
        """Copy deferred STATE0 mismatch fields into the next traj entry."""
        events = self._pending_state0_mismatch_fields
        if events:
            copied = [dict(fields) for fields in events]
            out["gt_state0_mismatch_events"] = copied
            out.update(copied[-1])
            self._pending_state0_mismatch_fields = []
        return out

    def _attach_pending_state1_mismatch(self, out: Dict) -> Dict:
        """Copy deferred STATE1 mismatch fields into the next traj entry."""
        fields = self._pending_state1_mismatch_fields
        if fields:
            out.update(fields)
            self._pending_state1_mismatch_fields = None
        return out

    def _attach_pending_mismatches(self, out: Dict) -> Dict:
        out = self._attach_pending_state0_mismatch(out)
        out = self._attach_pending_state1_mismatch(out)
        unsafe_reason = getattr(self, "_snapshot_unsafe_reason", None)
        if unsafe_reason:
            out["gt_rollout_skipped_reason"] = unsafe_reason
        probe_s = float(getattr(self, "_snapshot_safety_probe_s", 0.0) or 0.0)
        if probe_s > 0.0:
            out["gt_snapshot_safety_probe_s"] = probe_s
        return out

    # ---------- rollout-skip policy ----------

    def _should_skip_rollout(self) -> bool:
        """Skip GT-rollout when no future exists or snapshotting is unsafe."""
        unsafe_reason = getattr(self, "_snapshot_unsafe_reason", None)
        if unsafe_reason:
            logger.info("GT-Rollout: skipping rollout: %s", unsafe_reason)
            return True
        # A scored last step (ScienceBoard) takes a normal action, so roll it out.
        if (
            getattr(self, "final_step_terminal_only", True)
            and self.current_step >= self.max_steps
        ):
            logger.info(
                "GT-Rollout: skipping rollout at step %d/%d (last step)",
                self.current_step,
                self.max_steps,
            )
            return True
        return False

    def _get_rollout_depth(self) -> int:
        """How many steps ahead to rollout. Capped by remaining steps."""
        remaining = self.max_steps - self.current_step
        if not getattr(self, "final_step_terminal_only", True):
            remaining += 1  # the last step also takes a normal action
        return min(self._rollout_depth, remaining)

    # ---------- delegations to gt_rollout.* modules ----------
    # Kept as methods so subclasses + monkeypatching in tests still work.

    def _get_active_window_name(self) -> Optional[str]:
        if self._controller is None:
            return None
        return self._controller.get_active_window_name()

    def _ground_candidate(
        self,
        valid_response: str,
        obs: Dict,
        current_step_tokens_ref: Optional[Dict] = None,
        grounding_tokens_ref: Optional[Dict] = None,
    ) -> bool:
        return ground_candidate(
            self,
            valid_response,
            obs,
            current_step_tokens_ref=current_step_tokens_ref,
            grounding_tokens_ref=grounding_tokens_ref,
        )

    def _save_rollout_screenshot(
        self, step_num: int, candidate_idx: int, screenshot_bytes: Optional[bytes]
    ) -> Optional[str]:
        return save_rollout_screenshot(self, step_num, candidate_idx, screenshot_bytes)

    def _drop_guest_page_cache(self) -> None:
        drop_guest_page_cache(self)

    def _get_balloon_target(self) -> int:
        return get_balloon_target(self)

    def _wait_for_vm_recovery(self, max_attempts: int = 30) -> bool:
        return wait_for_vm_recovery(self, max_attempts=max_attempts)

    def _ensure_snapshot_ready(self) -> None:
        ensure_snapshot_ready(self)

    def _rollout_single_action(
        self,
        action_dict: Dict,
        action_idx: int,
        *,
        valid_response: Optional[str] = None,
        obs: Optional[Dict] = None,
        current_step_tokens_ref: Optional[Dict] = None,
        policy_tokens_ref: Optional[Dict] = None,
        grounding_tokens_ref: Optional[Dict] = None,
    ) -> Tuple[List[Tuple[str, Optional[bytes]]], Optional[bytes]]:
        return rollout_single_action(
            self,
            action_dict,
            action_idx,
            valid_response=valid_response,
            obs=obs,
            current_step_tokens_ref=current_step_tokens_ref,
            policy_tokens_ref=policy_tokens_ref,
            grounding_tokens_ref=grounding_tokens_ref,
        )

    def _rollout_all_candidates(
        self,
        proposed_actions: List[Dict],
        *,
        valid_responses: Optional[List[str]] = None,
        obs: Optional[Dict] = None,
        current_step_tokens_ref: Optional[Dict] = None,
        policy_tokens_ref: Optional[Dict] = None,
        grounding_tokens_ref: Optional[Dict] = None,
    ) -> Tuple[List, List[Optional[bytes]], bool]:
        return rollout_all_candidates(
            self,
            proposed_actions,
            valid_responses=valid_responses,
            obs=obs,
            current_step_tokens_ref=current_step_tokens_ref,
            policy_tokens_ref=policy_tokens_ref,
            grounding_tokens_ref=grounding_tokens_ref,
        )

    def _fallback_to_default_judge(
        self,
        instruction,
        obs,
        valid_responses,
        proposed_actions,
        history_entries,
        *,
        current_step_tokens_ref,
        select_tokens_ref,
        policy_tokens_ref=None,
        grounding_tokens_ref=None,
        policy_response_done_time=0.0,
    ) -> Tuple[int, str, float]:
        """Delegate to base class judge selection."""
        return super()._select_candidate(
            instruction,
            obs,
            valid_responses,
            proposed_actions,
            history_entries,
            current_step_tokens_ref=current_step_tokens_ref,
            select_tokens_ref=select_tokens_ref,
            policy_response_done_time=policy_response_done_time,
        )

    def _select_candidate(
        self,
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
        if self._should_skip_rollout():
            return self._fallback_to_default_judge(
                instruction,
                obs,
                valid_responses,
                proposed_actions,
                history_entries,
                current_step_tokens_ref=current_step_tokens_ref,
                select_tokens_ref=select_tokens_ref,
                policy_response_done_time=policy_response_done_time,
            )
        try:
            return select_candidate(
                self,
                instruction,
                obs,
                valid_responses,
                proposed_actions,
                history_entries,
                current_step_tokens_ref=current_step_tokens_ref,
                select_tokens_ref=select_tokens_ref,
                policy_tokens_ref=policy_tokens_ref,
                grounding_tokens_ref=grounding_tokens_ref,
                policy_response_done_time=policy_response_done_time,
            )
        except SnapshotUnsafeError as exc:
            self._snapshot_unsafe_reason = exc.reason
            logger.info(
                "GT-Rollout: snapshot became unsafe before savevm; "
                "using default judge: %s",
                exc.reason,
            )
            return self._fallback_to_default_judge(
                instruction,
                obs,
                valid_responses,
                proposed_actions,
                history_entries,
                current_step_tokens_ref=current_step_tokens_ref,
                select_tokens_ref=select_tokens_ref,
                policy_response_done_time=policy_response_done_time,
            )

    def _run_candidate_selection(
        self,
        instruction,
        obs,
        valid_responses,
        proposed_actions,
        num_proposed_actions,
        refs,
        policy_response_done_time,
    ):
        if (
            getattr(self, "adaptive_policy", False)
            and num_proposed_actions > 1
            and not self._should_skip_rollout()
        ):
            start_async_savevm(self, expected_k=num_proposed_actions)
        return super()._run_candidate_selection(
            instruction,
            obs,
            valid_responses,
            proposed_actions,
            num_proposed_actions,
            refs,
            policy_response_done_time,
        )

    # ---------- reuse-mode predict ----------

    def _handle_reuse_exhausted(
        self, message: str, instruction: str, obs: Dict
    ) -> Dict:
        """Either fall back to live planning or fail fast in strict reuse mode."""
        if self._reuse_allow_live_fallback:
            logger.warning("%s, falling back to live predict", message)
            self._reuse_step_data = None
            return super().predict(instruction, obs)
        logger.warning(
            "%s — no more cached steps, terminating task (bare DONE, no VM dispatch)",
            message,
        )
        # Emit the bare "DONE" special action (not "agent.done()") so env.step
        # sets done=True without sending anything to the VM. Distinct from a
        # real agent.done() so trajectories show this was a reuse-exhaustion
        # exit, not a model-driven completion.
        return {
            "response": f"[REUSE-DONE] {message} — no cached actions remain, terminating.",
            "actions": ["DONE"],
            "num_proposed_actions": 0,
            "proposed_actions": [],
            "select_decision": "[REUSE-DONE] cached steps exhausted",
            "gt_rollouts_state0": [],
            "gt_rollouts": [],
            "gt_rollouts_grounded": [],
            "gt_rollouts_thoughts": [],
        }

    def _predict_reuse(self, instruction: str, obs: Dict) -> Dict:
        """Predict using cached actions from a previous run."""
        # current_step is 1-based (set by base class), traj step_num is also 1-based
        step_idx = self.current_step - 1  # 0-based index into _reuse_step_data

        if step_idx >= len(self._reuse_step_data):
            return self._handle_reuse_exhausted(
                "GT-Rollout reuse: no data for step %d (have %d steps)"
                % (self.current_step, len(self._reuse_step_data)),
                instruction,
                obs,
            )

        step_data = self._reuse_step_data[step_idx]
        cached_proposed = step_data.get("proposed_actions", [])
        cached_grounded = step_data.get("gt_rollouts_grounded", [])
        cached_action = step_data.get("action", "")

        if not cached_proposed:
            return self._handle_reuse_exhausted(
                "GT-Rollout reuse: step %d has no proposed_actions" % self.current_step,
                instruction,
                obs,
            )

        logger.info(
            "GT-Rollout reuse: step %d using %d cached actions",
            self.current_step,
            len(cached_proposed),
        )

        selected_idx = None
        for j, grounded_actions in enumerate(cached_grounded):
            if (
                grounded_actions
                and cached_action
                and grounded_actions[0] == cached_action
            ):
                selected_idx = j
                break
        selected_action_code = (
            cached_proposed[selected_idx].get("action", "")
            if selected_idx is not None and selected_idx < len(cached_proposed)
            else ""
        )

        # Keep the source run's proposed-action payload intact so the reuse
        # traj.jsonl looks like a normal GT-rollout step. Only fill in
        # pre_grounded when the source step did not already include it.
        proposed_actions = copy.deepcopy(cached_proposed)
        valid_responses = []
        for j, pa in enumerate(proposed_actions):
            if not isinstance(pa, dict):
                pa = {"action": str(pa or ""), "rationale": ""}
                proposed_actions[j] = pa
            pa.setdefault("action", "")
            pa.setdefault("rationale", "")
            # Attach pre-grounded pyautogui code if available.
            if j < len(cached_grounded) and cached_grounded[j]:
                pa.setdefault("pre_grounded", cached_grounded[j][0])
            valid_responses.append(pa.get("action", ""))

        # Run rollout only (savevm/loadvm) for state verification — skip judge.
        # Reuse the original run's judge selection.
        from mm_agents.gta1.gt_rollout.snapshot import (
            ensure_snapshot_ready,
            join_async_last_loadvm,
            publish_restored_main_cursor,
            start_async_last_loadvm,
        )
        from mm_agents.gta1.gt_rollout.all_candidates import rollout_all_candidates
        from mm_agents.gta1.gt_rollout.io_utils import save_rollout_screenshot

        t0 = time.time()
        self._gt_rollout_parallel_active = bool(
            self._parallel_mgr is not None and len(proposed_actions) > 1
        )

        # Pre-ground any candidates that still lack cached pyautogui code,
        # running in parallel with savevm (mirrors select.py's approach).
        # Without this, candidates with missing cached_grounded fall through to
        # rollout_single_action → ground_candidate → VLLM_UNAVAILABLE_TIMEOUT
        # (600 s retry loop), bloating the average grounding time.
        _t_pre_ground_start = time.time()
        _pre_ground_thread = threading.Thread(
            target=pre_ground_candidates,
            args=(self, proposed_actions, valid_responses, obs),
            daemon=True,
            name="gt-reuse-pre-ground",
        )
        _pre_ground_thread.start()

        _t_savevm = time.time()
        ensure_snapshot_ready(self)
        savevm_wait_s = time.time() - _t_savevm
        savevm_s = float(getattr(self, "_last_savevm_actual_s", savevm_wait_s) or 0.0)
        savevm_mode = getattr(self, "_last_savevm_mode", "unknown")
        recorded_wait_s = getattr(self, "_last_savevm_wait_s", None)
        if recorded_wait_s is not None:
            savevm_wait_s = float(recorded_wait_s or 0.0)

        _pre_ground_thread.join()
        pre_grounding_s = time.time() - _t_pre_ground_start

        # Strict replay bypasses select_candidate(), but cloned VMs still need
        # the live pointer position before State0 capture for deterministic
        # hover/click-open menus.
        publish_restored_main_cursor(self)

        _t_candidates = time.time()
        trajectories, rollout_state0_screenshots, _ = rollout_all_candidates(
            self,
            proposed_actions,
            valid_responses=valid_responses,
            obs=obs,
        )
        candidates_s = time.time() - _t_candidates
        restore_wait_s = 0.0
        warm_pool_on = bool(
            self._parallel_mgr
            and len(proposed_actions) > 1
            and getattr(self._parallel_mgr, "warm_pool_enabled", False)
        )
        if warm_pool_on:
            logger.info("GT-Rollout reuse: restoring main VM after warm rollout")
            start_async_last_loadvm(self)
            restore_wait_s = join_async_last_loadvm(self)
        rollout_s = time.time() - t0

        # Store only the winning rollout's first post-action screenshot so
        # predict() can verify the next-step observation against State 1.
        # Deeper horizon screenshots are judge context, not live-vs-rollout
        # assertions.
        if selected_idx is not None and selected_idx < len(trajectories):
            chosen_traj = trajectories[selected_idx]
            self._expected_next_screenshot = chosen_traj[0][1] if chosen_traj else None
            self._expected_next_screenshot_idx = selected_idx
            self._expected_next_vlc_rect = (
                getattr(self, "_gt_rollout_vlc_rects_last", {}) or {}
            ).get(selected_idx)
        else:
            self._expected_next_screenshot = None
            self._expected_next_screenshot_idx = None
            self._expected_next_vlc_rect = None

        # Aggregate per-candidate sub-timings into step-level totals so the
        # monitor can render the GT-rollout breakdown for reuse runs too.
        # Mirrors select.py's aggregation after rollout_all_candidates.
        _ROLLOUT_SUB_KEYS = (
            "grounding_s",
            "action_exec_s",
            "ui_settle_s",
            "screenshot_s",
            "ss_capture_s",
            "ss_encode_s",
            "ss_net_s",
            "loadvm_s",
            "recovery_s",
            "state0_capture_s",
            "state0_wait_s",
        )
        candidate_timings = getattr(self, "_rollout_candidate_timings", []) or []
        _active_cts = [ct for ct in candidate_timings if ct and not ct.get("skipped")]
        agg: Dict[str, Any] = {}
        for k in _ROLLOUT_SUB_KEYS:
            if k == "state0_wait_s":
                vals = [
                    ct.get(k, ct.get("state0_capture_s", 0.0)) for ct in _active_cts
                ]
            else:
                vals = [ct.get(k, 0.0) for ct in _active_cts]
            agg[k] = sum(vals)
        agg["savevm_s"] = savevm_s
        agg["savevm_wait_s"] = savevm_wait_s
        agg["savevm_mode"] = savevm_mode
        agg["async_savevm_bg_s"] = getattr(self, "_async_savevm_bg_elapsed", 0.0)
        agg["async_last_loadvm_bg_s"] = getattr(
            self, "_async_last_loadvm_bg_elapsed", 0.0
        )
        agg["async_last_loadvm_wait_s"] = restore_wait_s
        restore_s = getattr(self, "_async_last_loadvm_bg_elapsed", 0.0)
        if restore_s <= 0.0:
            restore_s = restore_wait_s
        agg["post_judge_restore_s"] = restore_s
        agg["pre_grounding_s"] = pre_grounding_s
        agg["ref_screenshot_s"] = 0.0
        agg["candidates_s"] = candidates_s
        agg["total_s"] = rollout_s
        agg["n_candidates"] = len(proposed_actions)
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
        agg["per_candidate_rollout_s"] = [
            (_candidate_rollout_seconds(ct) if (ct and not ct.get("skipped")) else None)
            for ct in candidate_timings
        ]
        _add_display_candidate_timing(agg, candidate_timings)
        _attribute_unreported_candidate_wall_time(agg)
        self._rollout_sub_timings = agg

        # Persist rollout screenshots for inspection
        step_num = self.current_step
        saved_state0_paths: List[Optional[str]] = []
        saved_paths: List[Optional[str]] = []
        if self._output_dir:
            for j, traj in enumerate(trajectories):
                state0_bytes = (
                    rollout_state0_screenshots[j]
                    if j < len(rollout_state0_screenshots)
                    else None
                )
                saved_state0_paths.append(
                    save_rollout_screenshot(
                        self, step_num, j, state0_bytes, suffix="state0"
                    )
                )
                horizon_paths: List[Optional[str]] = []
                for h, (_, screenshot_bytes) in enumerate(traj or []):
                    horizon_paths.append(
                        save_rollout_screenshot(
                            self,
                            step_num,
                            j,
                            screenshot_bytes,
                            suffix=(None if h == 0 else f"state{h + 1}"),
                        )
                    )
                saved_paths.append(
                    horizon_paths[0] if len(horizon_paths) == 1 else horizon_paths
                )
        else:
            saved_state0_paths = [None] * len(trajectories)
            saved_paths = [None] * len(trajectories)

        grounded_rollouts = list(
            getattr(self, "_gt_grounded_actions_last", cached_grounded)
        )
        rollout_actions = list(
            getattr(self, "_gt_rollout_actions_last", [[] for _ in trajectories])
        )
        rollout_thoughts = list(
            getattr(self, "_gt_rollout_thoughts_last", [[] for _ in trajectories])
        )
        grounding_failed = list(
            getattr(self, "_candidate_grounding_failed", [False] * len(trajectories))
        )

        # Use cached winning action (skip judge)
        cached_response = step_data.get("response", "")
        if not cached_response and selected_action_code:
            cached_response = (
                "Observation:\n[REUSE]\n"
                "Thought:\n[REUSE] Reusing the selected action from the source run.\n"
                f"Action:\n```python\n{selected_action_code}\n```"
            )
        cached_explaining = step_data.get("select_decision", "[REUSE] cached selection")
        actions_to_execute = [cached_action] if cached_action else []

        out = {
            "response": cached_response or f"[REUSE] step {self.current_step}",
            "actions": actions_to_execute,
            "num_proposed_actions": step_data.get(
                "num_proposed_actions", len(proposed_actions)
            ),
            "proposed_actions": proposed_actions,
            "select_decision": cached_explaining,
            "gt_rollouts_state0": saved_state0_paths,
            "gt_rollouts": saved_paths,
            "gt_rollouts_grounded": grounded_rollouts,
            "gt_rollouts_actions": rollout_actions,
            "gt_rollouts_thoughts": rollout_thoughts,
            "gt_rollouts_grounding_failed": grounding_failed,
            "total_tokens": 0,
            "policy_call_s": 0.0,
            "planner_call_s": 0.0,
            "judge_call_s": 0.0,
            "rollout_call_s": rollout_s,
        }
        sub_timings = getattr(self, "_rollout_sub_timings", None)
        if sub_timings is not None:
            out["rollout_sub_timings"] = sub_timings
            self._rollout_sub_timings = None

        # Increment step counter (normally done in super().predict())
        self.current_step += 1

        return out

    # ---------- predict + lifecycle ----------

    def _reset_async_savevm_state(self) -> None:
        """Clear async snapshot telemetry fields at start of a step.

        Does NOT touch the thread handles — those are owned by their own
        join points. If a stale thread is here we shouldn't silently discard
        it; the paired _join_*_on_error handlers deal with leftover threads
        during error unwind.
        """
        # Keep a captured error paired with its thread until that thread is
        # joined; clearing it here can turn a failed snapshot into a false
        # success on the next step.
        if getattr(self, "_async_savevm_thread", None) is None:
            self._async_savevm_error = None
        self._async_savevm_bg_elapsed = 0.0
        self._async_savevm_wait_s = 0.0
        self._last_savevm_mode = "not-run"
        self._last_savevm_actual_s = 0.0
        self._last_savevm_wait_s = 0.0
        self._async_ref_state0_error = None
        self._async_ref_state0_frame = None
        self._async_ref_state0_bg_elapsed = 0.0
        self._async_ref_state0_wait_s = 0.0
        self._async_last_loadvm_error = None
        self._async_last_loadvm_bg_elapsed = 0.0
        self._async_last_loadvm_wait_s = 0.0

    def _drain_async_savevm(
        self, *, suppress_error: bool = False
    ) -> Optional[BaseException]:
        """Join async savevm, clear paired state, and surface its error."""
        savevm_thread = getattr(self, "_async_savevm_thread", None)
        join_error = None
        joined = savevm_thread is None
        if savevm_thread is not None:
            try:
                savevm_thread.join()
            except BaseException as exc:  # noqa: BLE001
                if suppress_error:
                    logger.warning(
                        "GT-Rollout: join-on-error savevm thread.join failed: %s",
                        exc,
                    )
                else:
                    join_error = exc
                is_alive = getattr(savevm_thread, "is_alive", None)
                if callable(is_alive):
                    try:
                        joined = not is_alive()
                    except BaseException:  # noqa: BLE001
                        joined = False
            else:
                joined = True
            if joined:
                self._async_savevm_thread = None

        captured = getattr(self, "_async_savevm_error", None)
        if joined:
            self._async_savevm_error = None
        if join_error is not None:
            raise join_error
        if captured is not None and not suppress_error:
            raise captured
        return captured

    def _join_async_savevm_on_error(self) -> None:
        """Best-effort join of in-flight async savevm + last-loadvm threads
        when predict() is unwinding via an exception. Swallows thread errors
        (the outer exception takes precedence)."""
        captured = self._drain_async_savevm(suppress_error=True)
        while getattr(self, "_async_savevm_thread", None) is not None:
            captured = self._drain_async_savevm(suppress_error=True)
        if captured is not None and getattr(self, "_async_savevm_thread", None) is None:
            logger.warning(
                "GT-Rollout: discarded async savevm error during error unwind: %s",
                captured,
            )

        # Reference restore may be waiting on the warm prefetch main-release
        # barrier. Drain it before discarding the candidate prefetch.
        try:
            discard_async_reference_state0(self)
        except BaseException as e:  # noqa: BLE001
            logger.warning(
                "GT-Rollout: discarded async reference State0 error during "
                "error unwind: %s",
                e,
            )
        self._discard_warm_reload_prefetch()

        # Use the lifecycle join rather than Thread.join directly: warm judge
        # overlap may own a paused main VM, and this helper resumes/recover it
        # before surfacing (and here discarding) any restore error.
        if getattr(self, "_async_last_loadvm_thread", None) is not None or getattr(
            self, "_async_last_loadvm_pause_after_restore", False
        ):
            try:
                join_async_last_loadvm(self)
            except BaseException as e:  # noqa: BLE001
                logger.warning(
                    "GT-Rollout: discarded async last-loadvm error during "
                    "error unwind: %s",
                    e,
                )

    def _discard_warm_reload_prefetch(self) -> None:
        """Drain an unused prefetch and resume any paused candidate VMs."""
        parallel_mgr = getattr(self, "_parallel_mgr", None)
        discard = getattr(parallel_mgr, "discard_warm_reload_prefetch", None)
        if not callable(discard):
            return
        try:
            discard()
        except BaseException as exc:  # noqa: BLE001 - cleanup must stay best effort
            logger.warning("Warm prefetch: discard failed: %s", exc)

    def predict(self, instruction: str, obs: Dict) -> Dict:
        """Call the policy (overlapped with async savevm), then rollout candidates.

        When ``GT_ROLLOUT_ASYNC_SAVEVM=1`` (default), exact-K policy launches
        savevm in a background thread before ``super().predict()`` runs the
        policy LLM, and joins inside ``ensure_snapshot_ready`` in the select
        phase. Adaptive policy may emit one candidate, so it starts savevm only
        after candidate selection confirms there is more than one candidate.
        Set ``GT_ROLLOUT_ASYNC_SAVEVM=0`` to fall back to the fully-sync path.
        """
        self._current_instruction = instruction
        self._reset_async_savevm_state()
        reset_snapshot_safety_state(self)
        # Clear stale cached grounded pg_code from previous step; select_candidate
        # will repopulate if rollout runs this step. Prevents reuse in paths
        # where rollout is skipped (_should_skip_rollout, judge-fallback, etc.).
        self._selected_candidate_pyautogui = None

        # Verify the new observation matches the winning rollout's post-action
        # screenshot stored at the end of the previous step. STATE1 mismatches
        # are warnings now; the returned metadata is attached to this step so
        # the monitor can still show the task under MISMATCH.
        expected_ss = getattr(self, "_expected_next_screenshot", None)
        expected_idx = getattr(self, "_expected_next_screenshot_idx", 0)
        if expected_ss is not None:
            self._expected_next_screenshot = None
            self._expected_next_screenshot_idx = None
            if not getattr(self, "_has_open_tabs", False):
                mismatch_fields = assert_state1_matches_expected(
                    self, obs.get("screenshot"), expected_ss, expected_idx
                )
                if mismatch_fields:
                    self._pending_state1_mismatch_fields = mismatch_fields
            self._expected_next_vlc_rect = None

        if self._should_skip_rollout():
            return self._attach_pending_mismatches(super().predict(instruction, obs))

        # Reuse mode: skip policy LLM, use cached actions
        if self._reuse_step_data is not None:
            return self._attach_pending_mismatches(
                self._predict_reuse(instruction, obs)
            )

        # QEMU can rewind guest RAM/disk/TCP state, but package-store servers
        # and host-side sockets keep moving. Never snapshot an active Snap
        # transaction: select normally and commit only on the live main VM.
        probe_snapshot_safety(self)
        if self._should_skip_rollout():
            return self._attach_pending_mismatches(super().predict(instruction, obs))

        # Launch async savevm overlapped with exact-K policy LLM. Adaptive policy
        # may return a single candidate, in which case base selection skips
        # rollout/judge; delay savevm for adaptive until _run_candidate_selection
        # knows rollout is actually needed.
        if not getattr(self, "adaptive_policy", False):
            start_async_savevm(self)

        try:
            out = super().predict(instruction, obs)
        except BaseException:
            # Join any in-flight savevm thread before the exception propagates
            # so it can't race with the next step's reset of these fields.
            self._join_async_savevm_on_error()
            raise

        # A safety failure can race selection: the worker may delete its
        # snapshot and set unsafe metadata before _select_candidate observes
        # it and intentionally falls back to the default judge.
        try:
            self._drain_async_savevm()
        except SnapshotUnsafeError as exc:
            self._snapshot_unsafe_reason = exc.reason
        except BaseException:
            self._join_async_savevm_on_error()
            raise

        # Exact-K should consume prefetch in warm rollout. Drain defensively if
        # policy/selection returned through a one-candidate or skip path.
        discard_async_reference_state0(self)
        self._discard_warm_reload_prefetch()

        # Split the combined judge_call_s (rollout + judge LLM) returned by
        # _select_candidate into separate fields so the monitor can show
        # "Avg GT rollout time per step" alongside the real judge LLM time.
        rollout_s = getattr(self, "_rollout_call_s", None)
        judge_only_s = getattr(self, "_gt_judge_call_s", None)
        if rollout_s is not None:
            out["rollout_call_s"] = rollout_s
        if judge_only_s is not None:
            out["judge_call_s"] = judge_only_s
        raw_gt_judge_response = getattr(self, "_gt_judge_raw_response_last", "")
        if raw_gt_judge_response:
            out["raw_gt_judge_response"] = raw_gt_judge_response
        # Sub-phase timing breakdown for the monitor.
        sub_timings = getattr(self, "_rollout_sub_timings", None)
        if sub_timings is not None:
            out["rollout_sub_timings"] = sub_timings
        # Clear so a fall-through (skip rollout) on the next step doesn't reuse stale values.
        self._rollout_call_s = None
        self._gt_judge_call_s = None
        self._gt_judge_raw_response_last = ""
        self._rollout_sub_timings = None
        return self._attach_pending_mismatches(out)

    def cleanup_snapshot(self, *, final: bool = False) -> None:
        cleanup_snapshot_resources(self, final=final)

    def notify_action_committed(self) -> None:
        """Called after the selected action is executed on the VM.

        Since the VM state has changed, invalidate the snapshot so
        the next step's _select_candidate will savevm the new state.
        """
        self._has_active_snapshot = False
